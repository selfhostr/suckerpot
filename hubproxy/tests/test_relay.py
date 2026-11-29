"""The fixed-destination relay of split nodes (M39)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from hubproxy.config import ConfigError
from hubproxy.relay import Relay, RelaySettings, health, main, parse_target, probe


@asynccontextmanager
async def echo_server() -> AsyncIterator[int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            writer.write(data[::-1])
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield int(server.sockets[0].getsockname()[1])
    finally:
        server.close()
        await server.wait_closed()


def settings(port: int, **kw: int) -> RelaySettings:
    # 127.0.0.1 is refused by parse_target; tests build the settings directly.
    return RelaySettings(target_host="127.0.0.1", target_port=port, listen_port=0, **kw)


async def test_bytes_are_forwarded_unchanged_both_ways() -> None:
    async with echo_server() as port:
        relay = Relay(settings(port))
        listen = await relay.start("127.0.0.1")
        reader, writer = await asyncio.open_connection("127.0.0.1", listen)
        payload = bytes(range(256)) * 300
        writer.write(payload)
        await writer.drain()
        got = await asyncio.wait_for(reader.readexactly(len(payload)), 5)
        assert got == payload[::-1]
        writer.close()
        await relay.stop()
        assert relay.counters["accepted"] == 1


async def test_connection_cap() -> None:
    async with echo_server() as port:
        relay = Relay(settings(port, max_conns=1))
        listen = await relay.start("127.0.0.1")
        r1, w1 = await asyncio.open_connection("127.0.0.1", listen)
        w1.write(b"ab")
        assert await asyncio.wait_for(r1.readexactly(2), 5) == b"ba"
        r2, w2 = await asyncio.open_connection("127.0.0.1", listen)
        assert await asyncio.wait_for(r2.read(10), 5) == b""
        assert relay.counters["refused_cap"] == 1
        w1.close()
        w2.close()
        await relay.stop()


async def test_upstream_down_closes_the_client() -> None:
    async with echo_server() as port:
        pass  # the port is closed now
    relay = Relay(settings(port))
    listen = await relay.start("127.0.0.1")
    reader, writer = await asyncio.open_connection("127.0.0.1", listen)
    assert await asyncio.wait_for(reader.read(10), 5) == b""
    assert relay.counters["upstream_failed"] == 1
    writer.close()
    await relay.stop()


async def test_idle_connection_is_closed() -> None:
    async with echo_server() as port:
        relay = Relay(RelaySettings("127.0.0.1", port, listen_port=0, idle_s=1))
        listen = await relay.start("127.0.0.1")
        reader, writer = await asyncio.open_connection("127.0.0.1", listen)
        assert await asyncio.wait_for(reader.read(10), 5) == b""
        writer.close()
        await relay.stop()


async def test_probe_and_health() -> None:
    async with echo_server() as port:
        assert await probe(settings(port)) is True
        relay = Relay(settings(port))
        listen = await relay.start("127.0.0.1")
        assert await asyncio.to_thread(health, listen) is True
        await relay.stop()
    assert await probe(settings(port), wait_s=2) is False


async def test_health_never_opens_a_connection_to_the_target() -> None:
    """The healthcheck runs every 30 s: it must not make the relay connect upstream."""
    upstream = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal upstream
        upstream += 1
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    target = int(server.sockets[0].getsockname()[1])
    relay = Relay(settings(target))
    listen = await relay.start("127.0.0.1")
    try:
        for _ in range(3):
            assert await asyncio.to_thread(health, listen) is True
        await asyncio.sleep(0.1)
        assert upstream == 0
        assert relay.counters == {"accepted": 0, "refused_cap": 0, "upstream_failed": 0}
    finally:
        await relay.stop()
        server.close()
        await server.wait_closed()
    assert await asyncio.to_thread(health, listen) is False


def test_health_reads_listening_sockets_only(tmp_path: Path) -> None:
    table = tmp_path / "tcp"
    table.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue\n"
        "   0: 00000000:18EB 00000000:0000 0A 00000000:00000000\n"  # 0.0.0.0:6379 LISTEN
        "   1: 0100007F:1F90 0100007F:9C40 01 00000000:00000000\n"  # 127.0.0.1:8080 ESTABLISHED
    )
    assert health(6379, (str(table),)) is True
    assert health(8080, (str(table),)) is False
    assert health(6379, (str(tmp_path / "missing"),)) is False


@pytest.mark.parametrize("value", ["192.0.2.1", "redis", "corelink-1"])
def test_targets_accepted(value: str) -> None:
    assert parse_target(value) == value


@pytest.mark.parametrize(
    "value",
    ["", "0.0.0.0", "127.0.0.1", "224.0.0.1", "2001:db8::1", "core.example.org", "Redis", "a b"],
)
def test_targets_refused(value: str) -> None:
    with pytest.raises(ConfigError):
        parse_target(value)


def test_settings_from_env() -> None:
    s = RelaySettings.from_env({"RELAY_TARGET_HOST": "192.0.2.1", "RELAY_TARGET_PORT": "6379"})
    assert (s.target_host, s.target_port, s.listen_port, s.max_conns) == (
        "192.0.2.1",
        6379,
        6379,
        64,
    )
    for bad in ({"RELAY_TARGET_PORT": "0"}, {"RELAY_LISTEN_PORT": "80"}, {"RELAY_MAX_CONNS": "x"}):
        with pytest.raises(ConfigError):
            RelaySettings.from_env({"RELAY_TARGET_HOST": "redis", **bad})


def test_main_refuses_bad_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAY_TARGET_HOST", raising=False)
    assert main([]) == 2
    monkeypatch.setenv("RELAY_TARGET_HOST", "redis")
    assert main(["--bogus"]) == 2


async def test_per_source_cap_leaves_room_for_other_sources() -> None:
    async with echo_server() as port:
        relay = Relay(RelaySettings("127.0.0.1", port, listen_port=0, max_per_source=2))
        listen = await relay.start("127.0.0.1")
        held = []
        for _ in range(2):
            r, w = await asyncio.open_connection("127.0.0.1", listen)
            w.write(b"ok")
            assert await asyncio.wait_for(r.readexactly(2), 5) == b"ko"
            held.append(w)
        # A third connection from the same address is closed at once.
        r3, w3 = await asyncio.open_connection("127.0.0.1", listen)
        assert await asyncio.wait_for(r3.read(10), 5) == b""
        assert relay.counters["refused_source_cap"] == 1
        # Another address still gets through (127.0.0.2 is loopback on Linux).
        r4, w4 = await asyncio.open_connection("127.0.0.1", listen, local_addr=("127.0.0.2", 0))
        w4.write(b"ab")
        assert await asyncio.wait_for(r4.readexactly(2), 5) == b"ba"
        # Closing one frees a slot for the first address again.
        held.pop().close()
        await asyncio.sleep(0.2)
        r5, w5 = await asyncio.open_connection("127.0.0.1", listen)
        w5.write(b"xy")
        assert await asyncio.wait_for(r5.readexactly(2), 5) == b"yx"
        for w in (*held, w3, w4, w5):
            w.close()
        await relay.stop()


async def test_half_close_does_not_keep_the_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client that closes its sending half while the upstream stays silent is closed soon."""
    import hubproxy.relay as relay_mod

    monkeypatch.setattr(relay_mod, "HALF_CLOSE_GRACE_S", 0.2)

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(30)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    relay = Relay(RelaySettings("127.0.0.1", port, listen_port=0, max_conns=1))
    listen = await relay.start("127.0.0.1")
    reader, writer = await asyncio.open_connection("127.0.0.1", listen)
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(10), 5) == b""
    await asyncio.sleep(0.1)
    assert relay._active == 0
    writer.close()
    await relay.stop()
    server.close()


async def test_a_peer_that_never_reads_is_timed_out() -> None:
    """drain() is inside the idle timeout: a client that stops reading cannot pin the slot."""
    gate = asyncio.Event()

    async def flood(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        chunk = b"x" * 65536
        try:
            while not gate.is_set():
                writer.write(chunk)
                await writer.drain()
        except OSError:
            pass

    server = await asyncio.start_server(flood, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    relay = Relay(RelaySettings("127.0.0.1", port, listen_port=0, idle_s=10))
    object.__setattr__(relay.settings, "idle_s", 1)  # below the configurable floor, for speed
    listen = await relay.start("127.0.0.1")
    _, writer = await asyncio.open_connection("127.0.0.1", listen)  # never reads
    for _ in range(50):
        await asyncio.sleep(0.2)
        if relay._active == 0 and relay.counters["accepted"] == 1:
            break
    assert relay._active == 0
    gate.set()
    writer.close()
    await relay.stop()
    server.close()


def test_idle_is_capped_at_valkeys_timeout() -> None:
    assert RelaySettings.from_env({"RELAY_TARGET_HOST": "redis"}).idle_s == 300
    with pytest.raises(ConfigError):
        RelaySettings.from_env({"RELAY_TARGET_HOST": "redis", "RELAY_IDLE_S": "3600"})
    s = RelaySettings.from_env({"RELAY_TARGET_HOST": "redis", "RELAY_MAX_PER_SOURCE": "4"})
    assert s.max_per_source == 4
