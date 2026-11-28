"""The fixed-destination relay of split nodes (M39)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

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
