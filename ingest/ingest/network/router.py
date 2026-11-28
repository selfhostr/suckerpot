"""Which hub to talk to, when the node knows a primary and a standby hub (design M40 section 5).

The node talks to the first hub of ``NETWORK_HUB_URL`` that proves, in a ``GET /v1/info?role=1``
answer signed by a pinned key, that it is the active hub. Every answer of every hub is still
checked against the pinned key set by ``HubClient``; this module only decides the base URL.

* With one URL the router is a constant: it never probes, so a single-hub node behaves exactly as
  before M40.
* A process starts on the primary without probing (a standby answers a signed ``hub_standby``
  anyway, which moves the node). A first epoch scan follows a few minutes later, then one every
  six hours.
* The epoch is the node-side fence: the highest epoch seen in any verified answer. A hub that says
  ``active`` with a lower epoch is an old primary that came back without a fence, never chosen.
  A tie never moves a node off the hub it uses.
* A failure (unreachable, unsigned error, signed ``hub_standby``) marks the hub; the next call
  probes again in list order, so a primary that only had a hiccup is chosen again.
* A probe that the hub rate-limits says nothing about the hub: the node keeps its hub.
* On a later hub the router probes the earlier ones on a backoff schedule and goes back only to a
  hub that is active with a higher epoch than the current one (a failback is a promotion).
  Returning and failing again within an hour doubles the wait (no flapping).

One router per process and hub list (``shared_router``), so every ``HubClient`` of the worker,
the verifier and the CLI shares the choice. Nothing here logs a URL or an answer.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

RETURN_FIRST_S: Final = 10 * 60.0
RETURN_MAX_S: Final = 2 * 3600.0
FLAP_WINDOW_S: Final = 3600.0
RESELECT_FIRST_S: Final = 60.0
RESELECT_MAX_S: Final = 30 * 60.0
SCAN_FIRST_S: Final = 5 * 60.0
SCAN_EVERY_S: Final = 6 * 3600.0


class NoActiveHub(Exception):
    """No listed hub proved that it is the active hub (all down, or the standby not promoted)."""


class ProbeLimited(Exception):
    """The hub rate-limited the probe (an unsigned 429): no statement about the hub."""


@dataclass(frozen=True, slots=True)
class HubView:
    """What one verified ``/v1/info?role=1`` answer said. ``None`` from a probe: no usable answer
    (unreachable, unsigned, a key outside the pinned set, not ``spn/1``)."""

    active: bool
    epoch: int
    limited: bool = False  # the probe was rate-limited: nothing is known


LIMITED: Final = HubView(active=False, epoch=0, limited=True)

Probe = Callable[[str], Awaitable[HubView | None]]


class HubRouter:
    def __init__(self, urls: tuple[str, ...], *, clock: Callable[[], float] = time.monotonic):
        if not urls:
            raise ValueError("no hub configured")
        self.urls = urls
        self.hosts = tuple((urlsplit(u).hostname or "").lower() for u in urls)
        self._clock = clock
        self._lock = asyncio.Lock()
        self.current: int | None = 0  # optimistic start on the primary, no probe
        self.epoch = 0  # epoch of the current hub (0 until a probe told it)
        self.max_epoch = 0  # highest epoch seen in any verified answer (the fence)
        self._reselect = False
        self._reselect_at = 0.0
        self._reselect_backoff = RESELECT_FIRST_S
        self._scan_at = clock() + SCAN_FIRST_S
        self._return_at = 0.0
        self._return_wait = RETURN_FIRST_S  # between two probes of the earlier hubs (doubles)
        self._return_first = RETURN_FIRST_S  # first wait after a failover (doubles on a flap)
        self._returned_at: float | None = None
        self.switches = 0

    @property
    def single(self) -> bool:
        return len(self.urls) == 1

    @property
    def index(self) -> int:
        """The hub in use (0 is the primary); 0 until a hub is chosen."""
        return self.current or 0

    def host_allowed(self, host: str | None) -> bool:
        return bool(host) and (host or "").lower() in self.hosts

    async def base(self, probe: Probe) -> str:
        """The base URL for the next call. Probes only with several hubs, and only when due."""
        if self.single:
            return self.urls[0]
        async with self._lock:
            now = self._clock()
            if self._reselect or self.current is None:
                if now < self._reselect_at:
                    raise NoActiveHub("no_active_hub")
                await self._select(probe, now)
            elif now >= self._scan_at:
                await self._scan(probe, now)
            elif self.current > 0 and now >= self._return_at:
                await self._try_return(probe, now)
            assert self.current is not None  # noqa: S101
            return self.urls[self.current]

    def mark_failed(self, base: str) -> None:
        """The hub at ``base`` failed a call or said it is a standby: choose again next time."""
        if self.single or self.current is None or self.urls[self.current] != base:
            return
        self._reselect = True
        self._reselect_at = 0.0
        if self._returned_at is not None:
            if self._clock() - self._returned_at < FLAP_WINDOW_S:
                # Went back to an earlier hub and it failed again soon: wait longer next time.
                self._return_first = min(self._return_first * 2, RETURN_MAX_S)
            else:
                self._return_first = RETURN_FIRST_S
            self._returned_at = None

    # -- internals ----------------------------------------------------------------------------

    def _see(self, view: HubView | None) -> None:
        if view is not None and not view.limited and view.epoch > self.max_epoch:
            self.max_epoch = view.epoch

    async def _probe_all(self, probe: Probe) -> list[HubView | None]:
        views: list[HubView | None] = []
        for url in self.urls:
            view = await _safe(probe, url)
            self._see(view)
            views.append(view)
        return views

    def _fresh(self, views: list[HubView | None]) -> list[int]:
        """Active hubs not behind the highest epoch seen, in list order."""
        return [
            i
            for i, v in enumerate(views)
            if v is not None and v.active and v.epoch >= self.max_epoch
        ]

    async def _select(self, probe: Probe, now: float) -> None:
        previous = self.current
        views = await self._probe_all(probe)
        self._scan_at = now + SCAN_EVERY_S
        fresh = self._fresh(views)
        if not fresh:
            limited = [i for i, v in enumerate(views) if v is not None and v.limited]
            if limited:
                # A rate-limited probe says nothing: keep the hub (the next failure asks again).
                self._reselect = False
                self.current = previous if previous is not None else limited[0]
                return
            self.current = None
            self._reselect = True
            self._reselect_at = now + self._reselect_backoff
            self._reselect_backoff = min(self._reselect_backoff * 2, RESELECT_MAX_S)
            raise NoActiveHub("no_active_hub")
        self._reselect = False
        self._reselect_backoff = RESELECT_FIRST_S
        chosen = previous if previous in fresh else fresh[0]  # a tie keeps the current hub
        view = views[chosen]
        assert view is not None  # noqa: S101
        self._use(chosen, view.epoch, now)

    async def _scan(self, probe: Probe, now: float) -> None:
        """The periodic epoch check: move only to a hub with a higher epoch than the current one
        (an old primary that came back unfenced is never chosen, a tie never moves the node)."""
        assert self.current is not None  # noqa: S101
        views = await self._probe_all(probe)
        self._scan_at = now + SCAN_EVERY_S
        mine = views[self.current]
        if mine is None or mine.limited:
            return  # unknown here; a failed call makes the node choose again
        if mine.active and mine.epoch >= self.max_epoch:
            self.epoch = mine.epoch
            return
        fresh = self._fresh(views)
        if fresh:
            view = views[fresh[0]]
            assert view is not None  # noqa: S101
            self._use(fresh[0], view.epoch, now)

    async def _try_return(self, probe: Probe, now: float) -> None:
        assert self.current is not None  # noqa: S101
        for i in range(self.current):
            view = await _safe(probe, self.urls[i])
            self._see(view)
            if (
                view is not None
                and view.active
                and view.epoch > self.epoch
                and view.epoch >= self.max_epoch
            ):
                self._use(i, view.epoch, now)
                self._returned_at = now
                return
        self._return_wait = min(self._return_wait * 2, RETURN_MAX_S)
        self._return_at = now + self._return_wait

    def _use(self, index: int, epoch: int, now: float) -> None:
        previous, self.current, self.epoch = self.current, index, epoch
        if index > 0 and previous != index:
            # On a later hub: look at the earlier ones again after a while.
            self._return_wait = self._return_first
            self._return_at = now + self._return_wait
        if previous is not None and previous != index:
            self.switches += 1
            log.warning("network hub changed: now using hub %d of %d", index + 1, len(self.urls))


async def _safe(probe: Probe, url: str) -> HubView | None:
    try:
        return await probe(url)
    except asyncio.CancelledError:
        raise
    except ProbeLimited:
        return LIMITED
    except Exception:  # any failure of one probe only rules that hub out for now
        return None


_ROUTERS: dict[tuple[str, ...], HubRouter] = {}


def shared_router(urls: tuple[str, ...]) -> HubRouter:
    """The process-wide router of a hub list (so every client shares the choice)."""
    router = _ROUTERS.get(urls)
    if router is None:
        router = _ROUTERS[urls] = HubRouter(urls)
    return router
