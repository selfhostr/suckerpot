"""scripts/lib/trap_install.py: the trap pack installer of a split node's sensors host (M39).

It runs in the web sensor image (scripts/split.sh traps-import) and must accept exactly what the
sensor's own loader accepts: the same signature check, seq rules and bundle shape.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_trapsync import KEY, OTHER, Signer, bundle

from web_sensor.trapsync import ACTIVE, SIGNATURE

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "lib" / "trap_install.py"


def install(
    d: Path, data: bytes, sig: str, *, key: str = KEY.public
) -> tuple[int, dict[str, object]]:
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)],
        input=data,
        capture_output=True,
        env={
            "TRAP_PACK_KEY": key,
            "TRAP_PACKS_DIR": str(d),
            "TRAP_SIG_B64": base64.b64encode(sig.encode()).decode(),
        },
        timeout=60,
        check=False,
    )
    lines = proc.stdout.decode().strip().splitlines()
    assert len(lines) == 1, proc.stdout + proc.stderr
    return proc.returncode, json.loads(lines[0])


def signed(seq: int, signer: Signer = KEY, comment_seq: int | None = None) -> tuple[bytes, str]:
    data = bundle(seq)
    return data, signer.sign(data, f"suckerpot-traps seq={comment_seq or seq}")


def test_a_good_bundle_is_installed_as_ingest_would(tmp_path: Path) -> None:
    data, sig = signed(12)
    rc, out = install(tmp_path, data, sig)
    assert (rc, out) == (0, {"ok": True, "packs": 0, "seq": 12})
    assert (tmp_path / ACTIVE).read_bytes() == data
    assert (tmp_path / SIGNATURE).read_text() == sig
    assert sorted(p.name for p in tmp_path.iterdir()) == [ACTIVE, SIGNATURE]
    # The same bundle again changes nothing.
    assert install(tmp_path, data, sig)[1]["unchanged"] is True


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda: signed(12, OTHER), "wrong_key"),
        (lambda: (bundle(12), KEY.sign(bundle(13), "suckerpot-traps seq=12")), "bad_signature"),
        (lambda: signed(12, comment_seq=13), "wrong_seq"),
        (lambda: (b"[]", KEY.sign(b"[]", "suckerpot-traps seq=1")), "bad_bundle"),
        (lambda: (bundle(12), "not a signature"), "bad_format"),
    ],
)
def test_what_the_sensor_would_refuse_is_refused(tmp_path: Path, make, code: str) -> None:  # type: ignore[no-untyped-def]
    data, sig = make()
    rc, out = install(tmp_path, data, sig)
    assert rc == 1
    assert out == {"ok": False, "error": code}
    assert list(tmp_path.iterdir()) == []


def test_a_bundle_never_goes_back(tmp_path: Path) -> None:
    newer, newer_sig = signed(14)
    assert install(tmp_path, newer, newer_sig)[0] == 0
    older, older_sig = signed(12)
    rc, out = install(tmp_path, older, older_sig)
    assert rc == 1
    assert out == {"ok": False, "error": "older", "installed": 14, "seq": 12}
    assert (tmp_path / ACTIVE).read_bytes() == newer


def test_without_a_pack_key_nothing_is_installed(tmp_path: Path) -> None:
    data, sig = signed(12)
    # An empty key falls back to the release's network defaults, absent here: no key.
    rc, out = install(tmp_path, data, sig, key="<TRAP_PACK_KEY>")
    assert (rc, out) == (1, {"ok": False, "error": "no_key"})
    assert list(tmp_path.iterdir()) == []


def test_an_oversized_bundle_is_refused(tmp_path: Path) -> None:
    data = b" " * (1024 * 1024 + 1)
    rc, out = install(tmp_path, data, KEY.sign(data, "suckerpot-traps seq=1"))
    assert (rc, out) == (1, {"ok": False, "error": "too_large"})
