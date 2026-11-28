"""Install a signed trap pack bundle on the sensors host of a split node (M39).

Run by ``scripts/split.sh traps-import`` inside the node's own web sensor image, with no network,
as the sensor's user, with the ``trap-packs`` volume mounted at ``/traps``. It is not part of the
sensor: the sensor never writes that volume, and this file is not in its image.

The bundle comes on stdin, its minisign signature (base64) in ``TRAP_SIG_B64``. The checks are the
ones the web sensor makes when it loads a bundle, with the same code: the signature against the
release's trap pack public key (``TRAP_PACK_KEY``, else the network defaults in the image), the seq
named by the signature, the shape of the bundle, and no seq below the bundle already installed.
Only then are the signature and the bundle written, each atomically, as ingest writes them on a
core. The web sensor checks the signature again when it loads the bundle: this step adds no trust,
it only refuses a bad file early and says why.

Prints one JSON line: ``ok``, ``seq``, ``packs``, or ``error`` (a code). Never pack content.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
import sys
from pathlib import Path

from suckerpot_common import traps as fmt

from web_sensor import packsig
from web_sensor.trapsync import ACTIVE, SIGNATURE, SyncSettings

MAX_SIG = packsig.MAX_SIG_BYTES


def _result(**fields: object) -> int:
    sys.stdout.write(json.dumps(fields, sort_keys=True) + "\n")
    return 0 if fields.get("ok") else 1


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _installed_seq(directory: Path, key: packsig.PublicKey) -> tuple[int | None, bytes]:
    """The seq of the bundle already installed, when it verifies under this key."""
    try:
        data = (directory / ACTIVE).read_bytes()
        sig = (directory / SIGNATURE).read_text("ascii")
        return packsig.verify(data, sig, key), data
    except OSError, ValueError:
        return None, b""


def main() -> int:
    try:
        settings = SyncSettings.from_env()
    except ValueError:
        return _result(ok=False, error="bad_settings")
    if not settings.key:
        return _result(ok=False, error="no_key")
    try:
        key = packsig.parse_key(settings.key)
    except packsig.SignatureError:
        return _result(ok=False, error="bad_key")
    data = sys.stdin.buffer.read(fmt.MAX_BUNDLE_BYTES + 1)
    raw_sig = os.environ.get("TRAP_SIG_B64", "")
    if len(data) > fmt.MAX_BUNDLE_BYTES or len(raw_sig) > 2 * MAX_SIG:
        return _result(ok=False, error="too_large")
    try:
        sig = base64.b64decode(raw_sig, validate=True).decode("ascii")
    except binascii.Error, ValueError:
        return _result(ok=False, error="bad_signature_file")
    try:
        seq = packsig.verify(data, sig, key)
    except packsig.SignatureError as exc:
        return _result(ok=False, error=exc.code)
    try:
        doc = fmt.parse_bundle(data)
    except fmt.PackError:
        return _result(ok=False, error="bad_bundle")
    if int(doc["seq"]) != seq:
        return _result(ok=False, error="wrong_seq")
    directory = settings.directory
    current, current_data = _installed_seq(directory, key)
    if current is not None and seq < current:
        return _result(ok=False, error="older", seq=seq, installed=current)
    packs = len(doc["packs"])
    if current == seq and current_data == data:
        return _result(ok=True, seq=seq, packs=packs, unchanged=True)
    try:
        # The signature first, then the bundle (as ingest): a sensor that reads in between sees
        # a mismatch and tries again on its next check.
        _write_atomic(directory / SIGNATURE, sig.encode("ascii"))
        _write_atomic(directory / ACTIVE, data)
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        return _result(ok=False, error="write_failed")
    return _result(ok=True, seq=seq, packs=packs)


if __name__ == "__main__":
    raise SystemExit(main())
