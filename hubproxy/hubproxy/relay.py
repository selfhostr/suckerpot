"""Fixed-destination TCP relay for split nodes (M39, ``docs/dev/design/m39.md``).

``python -m hubproxy.relay`` accepts TCP connections on ``RELAY_LISTEN_PORT`` and forwards each
one, byte for byte, to ``RELAY_TARGET_HOST:RELAY_TARGET_PORT``. It never reads, parses or changes
the bytes: the traffic it carries is TLS between a sensor and Valkey, so it sees no password and
no event. It is not a proxy: the client cannot choose the destination.

Two instances run on a split node:

- ``corelink`` on the core: from the tunnel address (published port) to Valkey's TLS port;
- ``sensorlink`` on the sensors host: from the sensors' internal networks (alias ``redis``) to the
  core's tunnel address.

``--health`` checks that the relay listens on its own port (the container healthcheck). It reads
the kernel's socket table and never connects: a connection would make the relay open one to the
target, every 30 s (a TLS handshake error on Valkey, and one tunnel connection on a sensors host).
``--probe`` opens one TCP connection to the target and closes it (``just status`` on a sensors
host): exit 0 when the core answered.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import signal
import socket
import sys
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError

log = logging.getLogger("hubproxy.relay")

CHUNK = 65536
CONNECT_TIMEOUT_S = 10.0
# After one direction ends (half-close or error), the other gets this long to finish, then both
# sides are closed: a client cannot keep a slot by closing only its sending half.
HALF_CLOSE_GRACE_S = 5.0
REPORT_EVERY = 300.0
# A compose service name (one label, no dot): the core's "redis". Anything with a dot would be
# an outside name, which this relay never resolves.
_SERVICE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip() or str(default)
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ConfigError(f"{name} must be a whole number from {low} to {high}")
    return int(raw)


def parse_target(value: str) -> str:
    """An IPv4 address (not unspecified, loopback or multicast) or a compose service name."""
    host = value.strip()
    if not host:
        raise ConfigError("RELAY_TARGET_HOST is empty")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if _SERVICE.match(host):
            return host
        raise ConfigError("RELAY_TARGET_HOST must be an IPv4 address or a service name") from None
    if addr.version != 4 or addr.is_unspecified or addr.is_loopback or addr.is_multicast:
        raise ConfigError("RELAY_TARGET_HOST must be a usable IPv4 address")
    return str(addr)


@dataclass(frozen=True)
class RelaySettings:
    target_host: str
    target_port: int
    listen_port: int = 6379
    max_conns: int = 64
    # Per client address (0 = no per-address cap). sensorlink sets it, so one compromised sensor
    # cannot hold every slot; corelink leaves it at 0 (every connection comes from one host).
    max_per_source: int = 0
    # Not longer than Valkey's own idle timeout (redis.conf: timeout 300).
    idle_s: int = 300

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RelaySettings:
        return cls(
            target_host=parse_target(env.get("RELAY_TARGET_HOST", "")),
            target_port=_int(env, "RELAY_TARGET_PORT", 6379, 1, 65535),
            listen_port=_int(env, "RELAY_LISTEN_PORT", 6379, 1024, 65535),
            max_conns=_int(env, "RELAY_MAX_CONNS", 64, 1, 1024),
            max_per_source=_int(env, "RELAY_MAX_PER_SOURCE", 0, 0, 1024),
            idle_s=_int(env, "RELAY_IDLE_S", 300, 10, 300),
        )


async def open_upstream(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """A connection to the target with TCP keepalive on, so a dead tunnel is noticed."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError("no address")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setblocking(False)
        await loop.sock_connect(sock, infos[0][4])
    except BaseException:
        sock.close()
        raise
    return await asyncio.open_connection(sock=sock)


@dataclass
class Relay:
    settings: RelaySettings
    counters: dict[str, int] = field(
        default_factory=lambda: {"accepted": 0, "refused_cap": 0, "upstream_failed": 0}
    )
    _active: int = 0
    _per_source: dict[str, int] = field(default_factory=dict)
    _server: asyncio.Server | None = None
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    async def start(self, host: str = "0.0.0.0") -> int:  # noqa: S104 (see the module docstring)
        self._server = await asyncio.start_server(self._handle, host, self.settings.listen_port)
        return int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
        for task in list(self._tasks):
            task.cancel()

    async def _pipe(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                # The read AND the write: a peer that stops reading cannot hold the slot either.
                async with asyncio.timeout(self.settings.idle_s):
                    data = await src.read(CHUNK)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
        except OSError, TimeoutError, asyncio.IncompleteReadError:
            pass
        finally:
            with suppress(OSError, RuntimeError):
                if dst.can_write_eof():
                    dst.write_eof()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        # The client address only counts connections; it is never logged.
        peer = writer.get_extra_info("peername")
        source = str(peer[0]) if isinstance(peer, tuple) and peer else "?"
        cap = self.settings.max_per_source
        try:
            if self._active >= self.settings.max_conns:
                self.counters["refused_cap"] += 1
                return
            if cap and self._per_source.get(source, 0) >= cap:
                self.counters["refused_source_cap"] = self.counters.get("refused_source_cap", 0) + 1
                return
            self._active += 1
            self._per_source[source] = self._per_source.get(source, 0) + 1
            try:
                await self._relay(reader, writer)
            finally:
                self._active -= 1
                left = self._per_source.get(source, 1) - 1
                if left > 0:
                    self._per_source[source] = left
                else:
                    self._per_source.pop(source, None)
        finally:
            with suppress(OSError, RuntimeError):
                writer.close()
            if task is not None:
                self._tasks.discard(task)

    async def _relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        s = self.settings
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                up_reader, up_writer = await open_upstream(s.target_host, s.target_port)
        except OSError, TimeoutError:
            self.counters["upstream_failed"] += 1
            return
        self.counters["accepted"] += 1
        pipes = {
            asyncio.create_task(self._pipe(reader, up_writer)),
            asyncio.create_task(self._pipe(up_reader, writer)),
        }
        try:
            # When one direction ends, the other gets a short grace, then both are closed.
            _, pending = await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
            if pending:
                _, pending = await asyncio.wait(pending, timeout=HALF_CLOSE_GRACE_S)
        finally:
            for task in pipes:
                task.cancel()
            for task in pipes:
                with suppress(asyncio.CancelledError, OSError):
                    await task
            with suppress(OSError, RuntimeError):
                up_writer.close()


async def probe(settings: RelaySettings, wait_s: float = 5.0) -> bool:
    """One TCP connection to the target, closed at once."""
    try:
        async with asyncio.timeout(wait_s):
            _, writer = await open_upstream(settings.target_host, settings.target_port)
    except OSError, TimeoutError:
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


_TCP_LISTEN = "0A"


def health(port: int, tables: tuple[str, ...] = ("/proc/net/tcp", "/proc/net/tcp6")) -> bool:
    """A socket of this network namespace listens on ``port`` (read from the kernel's TCP
    tables). No connection is made, so the relay never opens one to its target for a check."""
    want = f"{port:04X}"
    for table in tables:
        try:
            # Read only: the static tests forbid open() (it could write) in the proxy's code.
            rows = Path(table).read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            # sl local_address rem_address st ...: local_address is HEXADDR:HEXPORT.
            if len(cols) > 3 and cols[3] == _TCP_LISTEN and cols[1].rpartition(":")[2] == want:
                return True
    return False


async def run(settings: RelaySettings) -> None:
    relay = Relay(settings)
    await relay.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("relay started max_conns=%d", settings.max_conns)
    last: dict[str, int] = {}
    while not stop.is_set():
        try:
            async with asyncio.timeout(REPORT_EVERY):
                await stop.wait()
        except TimeoutError:
            current = dict(relay.counters)
            if current != last:
                log.info("counters %s", current)  # counter names and totals only
                last = current
    await relay.stop()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = RelaySettings.from_env(os.environ)
    except ConfigError as exc:
        log.error("invalid configuration: %s", exc)
        return 2
    if args == ["--health"]:
        return 0 if health(settings.listen_port) else 1
    if args == ["--probe"]:
        return 0 if asyncio.run(probe(settings)) else 1
    if args:
        log.error("usage: python -m hubproxy.relay [--health | --probe]")
        return 2
    asyncio.run(run(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
