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
  When a scan finds the hub in use in that state and no hub meets the fence, the node stops using
  it and backs off (no active hub) until a hub at the fence answers.
  A tie never moves a node off the hub it uses.
* The fence survives a restart: the highest epoch each pinned hub key signed is kept in the
  database (``network_hub_epochs``) and loaded before the first call (``restore``). A node that
  knows an epoch does not start optimistically: its first call probes every hub, so an unfenced
  old primary with a lower epoch is never used, not even for a few minutes after a restart. An
  epoch signed by a key that is no longer pinned is ignored (a release that drops a leaked key
  also drops what it claimed).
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
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Protocol
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

RETURN_FIRST_S: Final = 10 * 60.0
RETURN_MAX_S: Final = 2 * 3600.0
FLAP_WINDOW_S: Final = 3600.0
RESELECT_FIRST_S: Final = 60.0
RESELECT_MAX_S: Final = 30 * 60.0
# When the only answers were rate-limited probes, the hubs are probably fine and busy (a fleet
# restarting behind one VPN exit): ask again sooner than after a real outage.
RESELECT_LIMITED_MAX_S: Final = 5 * 60.0
# The first probe round after a restart waits a random 0 to 60 s, so a fleet that restarts at
# once (an update) spreads its probes over the role-probe bucket (120 a minute per address).
START_JITTER_S: Final = 60.0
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
    key: str | None = None  # the pinned ``hub_key`` that signed the answer


LIMITED: Final = HubView(active=False, epoch=0, limited=True)

Probe = Callable[[str], Awaitable[HubView | None]]


class EpochStore(Protocol):
    """Where the fence is kept between two runs (``SqlHubEpochs`` in ``store.py``)."""

    async def load(self) -> dict[str, int]: ...
    async def save(self, epochs: dict[str, int], pinned: tuple[str, ...]) -> None: ...


class HubRouter:
    def __init__(
        self,
        urls: tuple[str, ...],
        *,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ):
        if not urls:
            raise ValueError("no hub configured")
        self.urls = urls
        self.hosts = tuple((urlsplit(u).hostname or "").lower() for u in urls)
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 (spreading load, not a secret)
        self._jitter_due = False  # the first probe round after a restart waits a little
        self.fence_unknown = False  # the stored fence could not be read: never choose blindly
        self.last_views: list[dict[str, object] | None] = [None] * len(urls)
        self._lock = asyncio.Lock()
        # The persistent fence: highest epoch per pinned hub key, and what is not saved yet.
        self._store: EpochStore | None = None
        self._pinned: tuple[str, ...] = ()
        self.key_epochs: dict[str, int] = {}
        self._dirty: set[str] = set()
        self.restored = False
        self.switched_at: float | None = None  # wall clock of the last change of hub
        self._last_used: int | None = None  # the hub of the last call (kept through an outage)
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

    async def restore(self, store: EpochStore | None, pinned: tuple[str, ...]) -> None:
        """Load the fence kept by an earlier run, once, before the first call. Only epochs signed
        by a key of ``pinned`` count. With a known epoch the first call probes every hub instead
        of using the primary unchecked. A single hub never probes and keeps nothing."""
        if self.single or self.restored:
            return
        async with self._lock:
            if self.restored:
                return
            self._store, self._pinned = store, tuple(pinned)
            loaded: dict[str, int] = {}
            if store is not None:
                try:
                    loaded = await store.load()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Unknown fence: check every hub before the first call rather than guess.
                    log.warning("network hub epochs not loaded (%s)", type(exc).__name__)
                    self.fence_unknown = True
                    if self._last_used is None:
                        self._verify_start()
                    return  # tried again at the next cycle
            self.restored = True
            self.fence_unknown = False
            for key, epoch in loaded.items():
                if key in self._pinned and epoch > self.key_epochs.get(key, 0):
                    self.key_epochs[key] = epoch
            known = max(self.key_epochs.values(), default=0)
            if known > self.max_epoch:
                self.max_epoch = known
            if self.max_epoch > self.epoch:
                self._verify_start()

    def _verify_start(self) -> None:
        """The hub in use is not known to meet the fence: the next call chooses among the probed
        hubs. An optimistic start (the primary, never checked) is dropped altogether, so that a
        rate-limited probe cannot keep it either."""
        if self.current == 0 and self.epoch == 0 and self._last_used is None:
            self.current = None
            self._jitter_due = True
        self._reselect = True
        self._reselect_at = 0.0

    def snapshot(self) -> dict[str, object]:
        """The router state for the worker's status row (no URL, only host names)."""
        index = self.current
        return {
            "index": None if index is None else index + 1,
            "slot": None if index is None else ("primary" if index == 0 else "standby"),
            "host": None if index is None else self.hosts[index],
            "hosts": list(self.hosts),
            "epoch": self.epoch,
            "max_epoch": self.max_epoch,
            "switches": self.switches,
            "switched_at": self.switched_at,
            "fence_unknown": self.fence_unknown,
            # What each listed hub said at its last probe, so a node that is fenced out can see it.
            "reported": list(self.last_views),
        }

    async def base(self, probe: Probe) -> str:
        """The base URL for the next call. Probes only with several hubs, and only when due."""
        if self.single:
            return self.urls[0]
        async with self._lock:
            now = self._clock()
            if self._reselect or self.current is None:
                if now < self._reselect_at:
                    raise NoActiveHub("no_active_hub")
                if self._jitter_due:
                    self._jitter_due = False
                    await self._sleep(self._rng.uniform(0.0, START_JITTER_S))
                    now = self._clock()
                await self._select(probe, now)
            elif now >= self._scan_at:
                await self._scan(probe, now)
            elif self.current > 0 and now >= self._return_at:
                await self._try_return(probe, now)
            await self._flush()
            assert self.current is not None  # noqa: S101
            self._last_used = self.current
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
        if view is None or view.limited:
            return
        if view.epoch > self.max_epoch:
            self.max_epoch = view.epoch
        if view.key is not None and view.epoch > self.key_epochs.get(view.key, 0):
            self.key_epochs[view.key] = view.epoch
            self._dirty.add(view.key)

    async def _flush(self) -> None:
        """Save a raised fence. A failure keeps it in memory and tries again at the next call."""
        if not self._dirty or self._store is None:
            return
        try:
            # Only the raised keys: a row the owner reset stays reset until a hub raises it again.
            raised = {k: self.key_epochs[k] for k in sorted(self._dirty)}
            await self._store.save(raised, self._pinned)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("network hub epochs not saved (%s)", type(exc).__name__)
            return
        self._dirty.clear()

    async def _probe_all(self, probe: Probe) -> list[HubView | None]:
        views: list[HubView | None] = []
        for url in self.urls:
            views.append(await self._probe_one(probe, url))
        return views

    async def _probe_one(self, probe: Probe, url: str) -> HubView | None:
        view = await _safe(probe, url)
        self._see(view)
        i = self.urls.index(url)
        if view is None:
            state = "none"
        elif view.limited:
            state = "limited"
        else:
            state = "active" if view.active else "standby"
        self.last_views[i] = {
            "host": self.hosts[i],
            "state": state,
            "epoch": view.epoch if view else 0,
        }
        return view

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
            await self._flush()
            limited = [i for i, v in enumerate(views) if v is not None and v.limited]
            # A rate-limited probe says nothing: keep the hub (the next failure asks again). With
            # no hub in use, take a rate-limited one blindly only while the fence is known to be
            # empty (no epoch seen, and the stored fence was read).
            blind_ok = self.max_epoch == 0 and not self.fence_unknown
            if limited and (previous is not None or blind_ok):
                self._reselect = False
                self.current = previous if previous is not None else limited[0]
                return
            self.current = None
            self._reselect = True
            wait = self._reselect_backoff
            if limited and all(v is None or v.limited for v in views):
                # Only rate limits (and unreachable hubs): busy, not down. Retry within 5 minutes,
                # spread a little so a fleet does not come back in step.
                wait = min(wait, RESELECT_LIMITED_MAX_S) * self._rng.uniform(0.8, 1.2)
            self._reselect_at = now + wait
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
        (an old primary that came back unfenced is never chosen, a tie never moves the node).
        When the current hub says ``active`` below the fence and no hub meets it, the node stops
        calling it and backs off as with no active hub, rather than feed a split-brain primary."""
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
            return
        if mine.active:
            # Behind the fence, and calls to it would keep succeeding: nothing else would move the
            # node. (A hub that says standby fails its next call with a signed hub_standby.)
            await self._flush()
            log.warning("network hub in use is behind the epoch fence: no active hub for now")
            self.current = None
            self._reselect = True
            self._reselect_at = now + self._reselect_backoff
            self._reselect_backoff = min(self._reselect_backoff * 2, RESELECT_MAX_S)
            raise NoActiveHub("no_active_hub")

    async def _try_return(self, probe: Probe, now: float) -> None:
        assert self.current is not None  # noqa: S101
        for i in range(self.current):
            view = await self._probe_one(probe, self.urls[i])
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
        if self._last_used is not None and self._last_used != index:
            self.switches += 1
            self.switched_at = self._wall()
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
