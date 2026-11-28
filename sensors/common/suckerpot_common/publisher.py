"""Publish events to the Redis stream. Only XADD is ever issued.

Publishing never raises on Redis problems (OOM, NOPERM, connection loss, timeouts): an
attacker-facing handler must not crash or hang because the queue is unhealthy. Failed events
are dropped, counted in ``dropped`` and logged at most once per error kind every 30 s. There
is no internal buffer, so memory use stays bounded.

A token bucket on serialized event bytes (``EVENTS_MAX_BYTES_PER_SEC``, default 200 kB/s, with
a burst of ``EVENTS_MAX_BYTES_BURST``, default 2 MB) is a last line of defence against a single
noisy attacker filling the disk. When it is empty, events are dropped without blocking and
counted in ``dropped_bytes`` / ``dropped_by_reason["byte_budget"]``. The lowest 10% of the
bucket is reserved for ``disconnect`` and ``login_attempt`` events so that session boundaries
and credentials survive a flood. A rate of 0 disables the limiter.

Split nodes (M39, ``docs/dev/design/m39.md``): a sensor on a sensors host reaches Valkey on the
core through a tunnel. Two opt-in settings, set only by ``docker-compose.sensors.yml``:

- ``REDIS_TLS=1`` with ``REDIS_TLS_CA`` (the core's CA certificate, base64 PEM): TLS 1.2 or newer,
  certificate and host name verified against that one CA only. The TLS context is built here
  (``pinned_context``), not by redis-py, whose default context would also load the system
  certificate store. The CA key was thrown away after signing the core's certificate, so trusting
  it pins that certificate.
- ``EVENTS_RETRY=1``: a connection error (refused, reset, timeout, TLS failure) no longer drops
  the event: ``publish`` waits and tries again with a backoff (0.5 s to 15 s) until it gets
  through or its task is cancelled. Valkey refusing the event (OOM, NOPERM) still drops it. The
  sensor's bounded queue in front of the publisher is then the outage buffer: once it is full the
  sink counts and drops new events, so memory stays bounded and the sensor keeps answering.

Without them the behaviour is exactly the one described above.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import os
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.connection import SSLConnection
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from suckerpot_common.models import Event, EventType

log = logging.getLogger("suckerpot.publisher")

DEFAULT_STREAM = "events"
DEFAULT_MAXLEN = 10_000
DEFAULT_BYTES_PER_SEC = 200_000
DEFAULT_BYTES_BURST = 2_000_000
RESERVED_SHARE = 0.10
PRIORITY_TYPES = frozenset({EventType.disconnect, EventType.login_attempt})
BYTE_BUDGET = "byte_budget"
SOCKET_TIMEOUT_S = 2.0
LOG_INTERVAL_S = 30.0
RETRY_FIRST_S = 0.5
RETRY_MAX_S = 15.0
MAX_CA_BYTES = 16_384

_ERRORS = (RedisError, OSError, TimeoutError)
# Errors that mean "the link is down", worth waiting for. AuthenticationError is a subclass of
# ConnectionError in redis-py: a wrong password waits too (fixing it delivers the queued events).
_LINK_ERRORS = (RedisConnectionError, RedisTimeoutError, OSError, TimeoutError)


def pinned_context(ca_pem: str) -> ssl.SSLContext:
    """A client TLS context that trusts ``ca_pem`` and nothing else (no system store)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # verify_mode REQUIRED, check_hostname on
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=ca_pem)
    return ctx


class PinnedSSLConnection(SSLConnection):
    """redis-py's TLS connection with our context: redis-py builds its own from
    ``ssl.create_default_context()``, which loads the system certificate store too."""

    def __init__(self, *, pinned_ca: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.ssl_context.context = pinned_context(pinned_ca)


class PublisherConfigError(ValueError):
    """A publisher setting from the environment is unusable."""


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def decode_ca(value: str) -> str:
    """The base64 PEM of ``REDIS_TLS_CA`` as PEM text; raises on anything else."""
    raw = value.strip()
    if not raw or len(raw) > MAX_CA_BYTES * 2:
        raise PublisherConfigError("REDIS_TLS_CA is empty or too large")
    try:
        pem = base64.b64decode(raw, validate=True).decode("ascii")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise PublisherConfigError("REDIS_TLS_CA is not base64 PEM") from exc
    if "-----BEGIN CERTIFICATE-----" not in pem or len(pem) > MAX_CA_BYTES:
        raise PublisherConfigError("REDIS_TLS_CA holds no certificate")
    return pem


class EventPublisher:
    """Async publisher. The `sensor` ACL user may only run XADD on the events stream."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 6379,
        username: str | None = None,
        password: str | None = None,
        stream: str = DEFAULT_STREAM,
        maxlen: int = DEFAULT_MAXLEN,
        client: Any = None,
        max_bytes_per_sec: float = DEFAULT_BYTES_PER_SEC,
        burst_bytes: float = DEFAULT_BYTES_BURST,
        clock: Callable[[], float] = time.monotonic,
        tls_ca: str | None = None,
        retry: bool = False,
        socket_timeout: float = SOCKET_TIMEOUT_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._retry = retry
        self._sleep = sleep
        self.link_down_since: float | None = None
        self.retries = 0
        self._stream = stream
        self._maxlen = maxlen
        self._clock = clock
        self._rate = float(max_bytes_per_sec)
        self._burst = float(max(burst_bytes, 1))
        self._tokens = self._burst
        self._refilled_at = clock()
        self.published = 0
        self.published_bytes = 0
        self.dropped = 0
        self.dropped_bytes = 0
        self.dropped_by_reason: dict[str, int] = {}
        self.dropped_by_error: dict[str, int] = {}
        self._last_log: dict[str, float] = {}
        tls: dict[str, Any] = {}
        if tls_ca is not None:
            # The one CA of this node, nothing from the system store; the host name ("redis",
            # the relay's alias) must match the certificate.
            tls = {
                "ssl": True,
                "ssl_ca_data": tls_ca,
                "ssl_cert_reqs": "required",
                "ssl_check_hostname": True,
                "ssl_min_version": ssl.TLSVersion.TLSv1_2,
            }
        # `client` is for tests. lib_name/lib_version=None stops redis-py from sending
        # CLIENT SETINFO, which the sensor ACL user is not allowed to run.
        self._redis: Any = client or Redis(
            host=host,
            port=port,
            username=username,
            password=password,
            decode_responses=True,
            socket_connect_timeout=socket_timeout,
            socket_timeout=socket_timeout,
            socket_keepalive=retry,
            retry=Retry(NoBackoff(), 0),
            lib_name=None,
            lib_version=None,
            **tls,
        )
        if tls_ca is not None and client is None:
            # Same settings, but the connections use the pinned context (see the module doc).
            pool = self._redis.connection_pool
            pool.connection_class = PinnedSSLConnection
            pool.connection_kwargs["pinned_ca"] = tls_ca

    async def check_link(self) -> str:
        """Connect and log in (TLS handshake against the pinned CA, then AUTH as the sensor's
        user) without sending any command. Returns "ok" or the error class name."""
        pool = self._redis.connection_pool
        try:
            conn = await pool.get_connection()
        except _ERRORS as exc:
            return type(exc).__name__
        await pool.release(conn)
        return "ok"

    @classmethod
    def from_env(cls) -> EventPublisher:
        tls_ca = None
        if _truthy(os.environ.get("REDIS_TLS")):
            tls_ca = decode_ca(os.environ.get("REDIS_TLS_CA", ""))
        try:
            timeout = float(os.environ.get("EVENTS_SOCKET_TIMEOUT_S") or SOCKET_TIMEOUT_S)
        except ValueError:
            timeout = SOCKET_TIMEOUT_S
        timeout = min(max(timeout, 0.5), 60.0)
        return cls(
            tls_ca=tls_ca,
            retry=_truthy(os.environ.get("EVENTS_RETRY")),
            socket_timeout=timeout,
            host=os.environ["REDIS_HOST"],
            port=int(os.environ.get("REDIS_PORT", "6379")),
            username=os.environ.get("REDIS_USER") or None,
            password=os.environ.get("REDIS_PASSWORD") or None,
            stream=os.environ.get("EVENTS_STREAM", DEFAULT_STREAM),
            maxlen=int(os.environ.get("EVENTS_MAXLEN") or DEFAULT_MAXLEN),
            max_bytes_per_sec=float(
                os.environ.get("EVENTS_MAX_BYTES_PER_SEC") or DEFAULT_BYTES_PER_SEC
            ),
            burst_bytes=float(os.environ.get("EVENTS_MAX_BYTES_BURST") or DEFAULT_BYTES_BURST),
        )

    def stats(self) -> dict[str, Any]:
        """Counters for the sensors' periodic stats logs."""
        return {
            "published": self.published,
            "published_bytes": self.published_bytes,
            "dropped": self.dropped,
            "dropped_bytes": self.dropped_bytes,
            "dropped_by_reason": dict(self.dropped_by_reason),
            "dropped_by_error": dict(self.dropped_by_error),
            "retries": self.retries,
            "link_down": self.link_down_since is not None,
        }

    def _admit(self, event: Event, size: int) -> bool:
        """Token bucket on bytes. Never blocks. Ordinary events may not dip into the reserve."""
        if self._rate <= 0:
            return True
        now = self._clock()
        elapsed = max(0.0, now - self._refilled_at)
        self._refilled_at = now
        self._tokens = min(self._burst, self._tokens + elapsed * self._rate)
        floor = 0.0 if event.type in PRIORITY_TYPES else self._burst * RESERVED_SHARE
        if self._tokens - size >= floor:
            self._tokens -= size
            return True
        self.dropped += 1
        self.dropped_bytes += size
        self.dropped_by_reason[BYTE_BUDGET] = self.dropped_by_reason.get(BYTE_BUDGET, 0) + 1
        self._log_rate_limited(BYTE_BUDGET, f"byte budget exhausted; total dropped={self.dropped}")
        return False

    def _log_rate_limited(self, kind: str, message: str) -> None:
        now = time.monotonic()
        if now - self._last_log.get(kind, -LOG_INTERVAL_S) >= LOG_INTERVAL_S:
            self._last_log[kind] = now
            log.warning("event dropped (%s): %s", kind, message)

    def _note_drop(self, exc: BaseException, count: int = 1) -> None:
        kind = type(exc).__name__
        self.dropped += count
        self.dropped_by_error[kind] = self.dropped_by_error.get(kind, 0) + count
        self.dropped_by_reason["redis_error"] = self.dropped_by_reason.get("redis_error", 0) + count
        self._log_rate_limited(kind, f"{exc}; total dropped={self.dropped}")

    async def publish(self, event: Event, *, stream: str | None = None) -> bool:
        """XADD one event. Returns True on success, False if it was dropped.

        ``stream`` overrides the constructor stream for this call.
        """
        fields = event.to_stream_fields()
        size = len(fields["event"].encode("utf-8"))
        if not self._admit(event, size):
            return False
        delay = RETRY_FIRST_S
        while True:
            try:
                await self._redis.xadd(
                    stream or self._stream, fields, maxlen=self._maxlen, approximate=True
                )
            except _LINK_ERRORS as exc:
                if not self._retry:
                    self._note_drop(exc)
                    return False
                # Keep the event and wait: the sink's bounded queue holds the ones behind it.
                if self.link_down_since is None:
                    self.link_down_since = self._clock()
                self.retries += 1
                now = time.monotonic()
                if now - self._last_log.get("link_down", -LOG_INTERVAL_S) >= LOG_INTERVAL_S:
                    self._last_log["link_down"] = now
                    log.warning(
                        "link down (%s), event kept, retrying in %.1fs", type(exc).__name__, delay
                    )
                await self._sleep(delay)
                delay = min(delay * 2, RETRY_MAX_S)
                continue
            except _ERRORS as exc:
                self._note_drop(exc)
                return False
            break
        if self.link_down_since is not None:
            log.warning("link back after %.0fs", self._clock() - self.link_down_since)
            self.link_down_since = None
        self.published += 1
        self.published_bytes += size
        return True

    async def publish_batch(
        self, events: Iterable[Event], *, stream: str | None = None
    ) -> list[bool]:
        """Pipeline XADDs. Returns one success flag per event, in order. Never raises."""
        batch = list(events)
        if not batch:
            return []
        flags = [False] * len(batch)
        admitted: list[tuple[int, dict[str, str], int]] = []
        for i, event in enumerate(batch):
            fields = event.to_stream_fields()
            size = len(fields["event"].encode("utf-8"))
            if self._admit(event, size):
                admitted.append((i, fields, size))
        if not admitted:
            return flags
        try:
            pipe = self._redis.pipeline(transaction=False)
            target = stream or self._stream
            for _, fields, _ in admitted:
                pipe.xadd(target, fields, maxlen=self._maxlen, approximate=True)
            results = await pipe.execute(raise_on_error=False)
        except _ERRORS as exc:
            self._note_drop(exc, len(admitted))
            return flags
        for (i, _, size), res in zip(admitted, results, strict=True):
            if isinstance(res, BaseException):
                self._note_drop(res)
            else:
                flags[i] = True
                self.published += 1
                self.published_bytes += size
        return flags

    async def publish_many(self, events: Iterable[Event], *, stream: str | None = None) -> int:
        """Like :meth:`publish_batch` but returns the number of events published."""
        return sum(await self.publish_batch(events, stream=stream))

    async def close(self) -> None:
        try:
            await self._redis.aclose()
        except _ERRORS:
            pass
