"""The worker refuses to start with a proxy set and a default route present."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hub import admin, egress_check, worker
from hub.config import Settings

HEADER = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
DEFAULT = "eth0\t00000000\t0100A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
LOCAL = "eth0\t0000A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"


def _file(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "route"
    path.write_text(HEADER + body, encoding="ascii")
    return path


def test_default_route_is_detected(tmp_path: Path) -> None:
    assert egress_check.has_default_route(_file(tmp_path, LOCAL + DEFAULT)) is True
    assert egress_check.has_default_route(_file(tmp_path, LOCAL)) is False
    assert egress_check.has_default_route(tmp_path / "missing") is None


def test_refuses_only_with_a_proxy_and_a_default_route(tmp_path: Path) -> None:
    with_default = _file(tmp_path, DEFAULT)
    assert not egress_check.egress_ok("http://proxy.example.org:8888", with_default)
    assert egress_check.egress_ok(None, with_default)  # no proxy: the direct mode
    assert egress_check.egress_ok(
        "http://proxy.example.org:8888", _file(tmp_path, LOCAL), tmp_path / "no-ipv6"
    )
    assert egress_check.CODE == "egress_default_route"


ZEROS = "0" * 32
V6_HEADER_LINES = (
    # a real default route, and the kernel's reject entry, which does not count
    f"{ZEROS} 00 {ZEROS} 00 fe800000000000000000000000000001 00000400 00000001 00000000 00000003 eth0\n"
)
V6_REJECT = f"{ZEROS} 00 {ZEROS} 00 {ZEROS} ffffffff 00000001 00000000 00200200 lo\n"


def test_ipv6_default_route_is_detected_and_reject_entries_are_not(tmp_path: Path) -> None:
    v4 = _file(tmp_path, LOCAL)
    v6 = tmp_path / "route6"
    v6.write_text(V6_REJECT, encoding="ascii")
    assert egress_check.egress_ok("http://proxy.example.org:8888", v4, v6)
    v6.write_text(V6_REJECT + V6_HEADER_LINES, encoding="ascii")
    assert not egress_check.egress_ok("http://proxy.example.org:8888", v4, v6)
    assert egress_check.egress_ok("http://proxy.example.org:8888", v4, tmp_path / "no-ipv6")


def test_an_unreadable_table_fails_closed_only_with_a_proxy(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    assert not egress_check.egress_ok("http://proxy.example.org:8888", missing)
    assert egress_check.egress_ok(None, missing)


async def test_online_admin_command_refuses_with_a_proxy_and_a_default_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress_check, "ROUTE_FILE", _file(tmp_path, DEFAULT))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.org:8888")
    engine = create_async_engine("postgresql+asyncpg://nobody@localhost/none")  # never connects
    lines: list[str] = []
    code = await admin.run(
        ["ranges", "refresh"],
        sessionmaker=async_sessionmaker(engine),
        out=lines.append,
        actor="op",
    )
    await engine.dispose()
    assert code == 1 and lines == [egress_check.CODE]


# --- HUB_EGRESS_REQUIRE_PROXY: no proxy where one is required ---


@pytest.mark.parametrize("value", ["true", "TRUE", " yes ", "1", "on", "anything"])
def test_proxy_requirement_is_on_for_any_value_but_an_off_one(value: str) -> None:
    assert egress_check.proxy_required(value)


@pytest.mark.parametrize("value", ["", "0", "false", "False", "no", "off"])
def test_proxy_requirement_off_values(value: str) -> None:
    assert not egress_check.proxy_required(value)


def test_proxy_requirement_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(egress_check.REQUIRE_VAR, raising=False)
    assert not egress_check.proxy_required()
    monkeypatch.setenv(egress_check.REQUIRE_VAR, "true")
    assert egress_check.proxy_required()


def test_refusal_codes(tmp_path: Path) -> None:
    (tmp_path / "local").mkdir()
    (tmp_path / "default").mkdir()
    local, default = _file(tmp_path / "local", LOCAL), _file(tmp_path / "default", DEFAULT)
    no6 = tmp_path / "no-ipv6"
    proxy = "http://egress:pw@hub-vpn:8888"
    # Required and missing: refused whatever the routes say (a direct route is the leak).
    assert egress_check.refusal(None, True, default, no6) == egress_check.PROXY_REQUIRED_CODE
    assert egress_check.refusal("", True, local, no6) == egress_check.PROXY_REQUIRED_CODE
    # Required and set: the default-route check still applies.
    assert egress_check.refusal(proxy, True, default, no6) == egress_check.CODE
    assert egress_check.refusal(proxy, True, local, no6) is None
    # Not required: the direct mode is allowed.
    assert egress_check.refusal(None, False, default, no6) is None
    assert egress_check.refusal(proxy, False, default, no6) == egress_check.CODE
    assert egress_check.PROXY_REQUIRED_CODE == "egress_proxy_required"


async def test_online_admin_command_refuses_without_a_required_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress_check, "ROUTE_FILE", _file(tmp_path, DEFAULT))
    for name in (
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(egress_check.REQUIRE_VAR, "true")
    engine = create_async_engine("postgresql+asyncpg://nobody@localhost/none")  # never connects
    lines: list[str] = []
    code = await admin.run(
        ["ranges", "refresh"],
        sessionmaker=async_sessionmaker(engine),
        out=lines.append,
        actor="op",
    )
    await engine.dispose()
    assert code == 1 and lines == [egress_check.PROXY_REQUIRED_CODE]


@pytest.mark.parametrize(
    ("env", "routes", "expected"),
    [
        ({egress_check.REQUIRE_VAR: "true"}, LOCAL, egress_check.PROXY_REQUIRED_CODE),
        ({"HTTPS_PROXY": "http://egress:pw@hub-vpn:8888"}, DEFAULT, egress_check.CODE),
    ],
)
async def test_worker_refuses_to_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env: dict[str, str],
    routes: str,
    expected: str,
) -> None:
    monkeypatch.setattr(egress_check, "ROUTE_FILE", _file(tmp_path, routes))
    monkeypatch.setattr(egress_check, "ROUTE6_FILE", tmp_path / "no-ipv6")
    for name in (
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(egress_check.REQUIRE_VAR, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    settings = SimpleNamespace(worker_database_url="postgresql+asyncpg://nobody@localhost/none")
    monkeypatch.setattr(Settings, "from_env", staticmethod(lambda: settings))
    assert await worker.main_async([]) == 3
    assert expected in caplog.text
