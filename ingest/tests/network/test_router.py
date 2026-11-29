"""Hub fallback on the node (design M40 section 5): which hub a node talks to, and when it moves.

Two fake hubs, each with its own signing key, both pinned. Every answer is signed with the real
netproto functions, so a client that skips a check fails here. Addresses are ``example.org``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from suckerpot_netproto import ProtoError, sign

from ingest.network import identity as ident
from ingest.network.client import HubClient, HubError, HubUnavailable
from ingest.network.config import NetworkSettings
from ingest.network.router import (
    FLAP_WINDOW_S,
    LIMITED,
    RESELECT_LIMITED_MAX_S,
    RESELECT_MAX_S,
    RETURN_FIRST_S,
    SCAN_EVERY_S,
    SCAN_FIRST_S,
    START_JITTER_S,
    HubRouter,
    HubView,
    NoActiveHub,
    ProbeLimited,
)

from .helpers import FakeGate

PRIMARY = "https://hub.example.org"
STANDBY = "https://hub2.example.org"
SEEDS = {"hub.example.org": bytes(range(32, 64)), "hub2.example.org": bytes(range(64, 96))}
KEYS = {h: sign.node_key(sign.public_key_of(s)) for h, s in SEEDS.items()}
NODE = {
    "node_id": "n1", "fingerprint": "0123abcd", "pseudonym": None, "country": None,
    "show_country": False, "enrolled_day": "2026-11-01", "eligible_from_day": "2026-11-15",
    "standing": "new", "active_days_14": 0,
}  # fmt: skip


@dataclass
class Hub:
    role: str | None = "active"  # None: a hub from before M40 (no role in /v1/info)
    epoch: int = 1
    up: bool = True
    key_override: bytes | None = None  # sign with a key nobody pinned
    claim_key: str | None = None  # name this key as hub_key in /v1/info (not the signing one)
    calls: list[str] = field(default_factory=list)


class Net:
    """Both hubs behind one mock transport."""

    def __init__(self) -> None:
        self.hubs = {"hub.example.org": Hub(), "hub2.example.org": Hub(role="standby")}

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        assert host in self.hubs, "a call left the configured hubs"
        hub = self.hubs[host]
        target = request.url.raw_path.decode()
        hub.calls.append(f"{request.method} {target}")
        if not hub.up:
            raise httpx.ConnectError("down")
        if target.startswith("/v1/info"):
            body: dict[str, Any] = {
                "protocols": ["spn/1"],
                "hub_key": hub.claim_key or KEYS[host],
                "pow": {"algorithm": "sha256-leading-zero-bits", "difficulty": 8},
                "limits": dict.fromkeys(
                    (
                        "max_observations_bytes",
                        "max_body_bytes",
                        "max_sources",
                        "max_payloads",
                        "max_c2",
                        "max_files",
                        "max_reveals",
                        "max_rechecks",
                    ),
                    1,
                ),
                "thresholds": {"min_nodes": 5, "min_age_days": 14},
                "today": "2026-11-28",
            }
            if target.endswith("?role=1") and hub.role is not None:
                body.update(role=hub.role, epoch=hub.epoch)
            return self._reply(request, host, 200, body)
        if hub.role == "standby":
            return self._reply(request, host, 503, {"error": "hub_standby"})
        if target.startswith("/v1/node"):
            return self._reply(request, host, 200, NODE)
        if target.startswith("/v1/observations"):
            return self._reply(
                request, host, 200, {"accepted": {}, "rejected": {}, "duplicate": False}
            )
        return self._reply(request, host, 404, {"error": "invalid_payload"})

    def _reply(
        self, request: httpx.Request, host: str, status: int, body: dict[str, Any]
    ) -> httpx.Response:
        raw = json.dumps(body).encode()
        nonce = request.headers.get(sign.H_NONCE, "")
        target = request.url.raw_path.decode()
        if request.headers.get(sign.H_SIGNATURE):
            binding = sign.RequestBinding.signed(
                request.method, target, request.headers[sign.H_KEY], nonce,
                request.headers[sign.H_SIGNATURE],
            )  # fmt: skip
        else:
            binding = sign.RequestBinding.unsigned(request.method, target, nonce, request.content)
        seed = self.hubs[host].key_override or SEEDS[host]
        sig = sign.sign_response(seed, binding, status, raw)
        return httpx.Response(status, content=raw, headers={sign.H_HUB_SIGNATURE: sig})


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def two_hub_settings(**kw: Any) -> NetworkSettings:
    env = {
        "NETWORK_ENABLED": "true",
        "NETWORK_HUB_URL": f"{PRIMARY},{STANDBY}",
        "NETWORK_HUB_KEY": ",".join(KEYS.values()),
        **kw,
    }
    return NetworkSettings.from_env(env)


async def no_sleep(seconds: float) -> None:
    SLEPT.append(seconds)


SLEPT: list[float] = []


def make(net: Net, clock: Clock, s: NetworkSettings | None = None) -> HubClient:
    s = s or two_hub_settings()
    router = HubRouter(s.hub_urls, clock=clock, sleep=no_sleep)
    return HubClient(
        s, ident.generate(), gate=FakeGate(),  # type: ignore[arg-type]
        client=httpx.AsyncClient(transport=httpx.MockTransport(net.handle)), router=router,
    )  # fmt: skip


# -- settings ------------------------------------------------------------------------------------


def test_the_hub_url_takes_an_ordered_list() -> None:
    s = two_hub_settings()
    assert s.hub_urls == (PRIMARY, STANDBY) and s.hub_url == PRIMARY
    assert s.hub_host == "hub.example.org" and len(s.hub_keys) == 2
    for bad in (
        f"{PRIMARY},{PRIMARY}",
        f"{PRIMARY},",
        f"{PRIMARY},http://hub2.example.org",
        f"{PRIMARY},{STANDBY},https://c.example.org,https://d.example.org",
    ):
        with pytest.raises(ValueError):
            two_hub_settings(NETWORK_HUB_URL=bad)


def test_a_single_url_is_unchanged() -> None:
    s = NetworkSettings.from_env(
        {"NETWORK_HUB_URL": PRIMARY + "/", "NETWORK_HUB_KEY": KEYS["hub.example.org"]}
    )
    assert s.hub_urls == (PRIMARY,) and HubRouter(s.hub_urls).single


# -- the client and the router together --------------------------------------------------------


async def test_a_single_hub_never_probes() -> None:
    net, clock = Net(), Clock()
    s = NetworkSettings.from_env(
        {"NETWORK_HUB_URL": PRIMARY, "NETWORK_HUB_KEY": KEYS["hub.example.org"]}
    )
    client = make(net, clock, s)
    await client.node()
    assert net.hubs["hub.example.org"].calls == ["GET /v1/node"]


async def test_a_node_starts_on_the_primary_without_probing_then_scans_rarely() -> None:
    net, clock = Net(), Clock()
    client = make(net, clock)
    await client.node()
    assert net.hubs["hub.example.org"].calls == ["GET /v1/node"]
    assert net.hubs["hub2.example.org"].calls == []
    clock.t += SCAN_FIRST_S + 1  # the first epoch scan
    await client.node()
    assert net.hubs["hub.example.org"].calls[-2:] == ["GET /v1/info?role=1", "GET /v1/node"]
    assert net.hubs["hub2.example.org"].calls == ["GET /v1/info?role=1"]
    clock.t += SCAN_EVERY_S / 2  # no new probe while the primary works
    await client.node()
    assert len(net.hubs["hub2.example.org"].calls) == 1


async def test_no_active_hub_writes_nowhere_and_backs_off() -> None:
    net, clock = Net(), Clock()
    net.hubs["hub.example.org"].up = False  # primary down, standby not promoted yet
    client = make(net, clock)
    with pytest.raises(HubUnavailable):
        await client.node()  # the optimistic first call fails
    with pytest.raises(HubUnavailable):
        await client.node()  # both probed: no active hub
    assert net.hubs["hub2.example.org"].calls == ["GET /v1/info?role=1"]
    probes = len(net.hubs["hub2.example.org"].calls)
    with pytest.raises(HubUnavailable):  # within the backoff: no probe at all
        await client.node()
    assert len(net.hubs["hub2.example.org"].calls) == probes


async def test_failover_to_a_promoted_standby_and_return_with_backoff() -> None:
    net, clock = Net(), Clock()
    client = make(net, clock)
    await client.node()
    # The primary dies; the standby is promoted (epoch 2).
    net.hubs["hub.example.org"].up = False
    net.hubs["hub2.example.org"].role, net.hubs["hub2.example.org"].epoch = "active", 2
    with pytest.raises(HubUnavailable):
        await client.node()  # the failed call is not retried elsewhere
    await client.node()
    assert net.hubs["hub2.example.org"].calls[-1] == "GET /v1/node"
    assert client.router.index == 1 and client.router.max_epoch == 2
    # The primary is back as a rebuilt replica: standby, epoch 2. No return yet.
    net.hubs["hub.example.org"].up, net.hubs["hub.example.org"].role = True, "standby"
    net.hubs["hub.example.org"].epoch = 2
    clock.t += RETURN_FIRST_S + 1
    await client.node()
    assert client.router.index == 1
    # A planned failback promotes the primary (epoch 3) and fences the standby.
    net.hubs["hub.example.org"].role, net.hubs["hub.example.org"].epoch = "active", 3
    net.hubs["hub2.example.org"].role = "standby"
    clock.t += RETURN_FIRST_S + 1  # the second wait is doubled: not due yet
    with pytest.raises(HubError) as err:
        await client.node()
    assert err.value.code == "hub_standby"  # signed: the standby said so; choose again
    await client.node()
    assert client.router.index == 0
    assert net.hubs["hub.example.org"].calls[-1] == "GET /v1/node"


async def test_an_unfenced_old_primary_with_a_lower_epoch_is_never_chosen() -> None:
    net, clock = Net(), Clock()
    client = make(net, clock)
    await client.node()
    net.hubs["hub.example.org"].up = False
    net.hubs["hub2.example.org"].role, net.hubs["hub2.example.org"].epoch = "active", 2
    with pytest.raises(HubUnavailable):
        await client.node()
    await client.node()
    # The old primary comes back WITHOUT a fence and claims to be active, at epoch 1.
    net.hubs["hub.example.org"].up = True
    for _ in range(4):
        clock.t += 3 * 3600
        await client.node()
        assert client.router.index == 1
    # After a restart of the node (a fresh router) it starts on the primary, and the first epoch
    # scan moves it to the higher epoch (the operator fence closes even this window).
    fresh = make(net, clock)
    await fresh.node()
    assert fresh.router.index == 0
    clock.t += SCAN_FIRST_S + 1
    await fresh.node()
    assert fresh.router.index == 1
    assert net.hubs["hub2.example.org"].calls[-1] == "GET /v1/node"


async def test_an_answer_signed_by_an_unpinned_key_rules_the_hub_out() -> None:
    net, clock = Net(), Clock()
    net.hubs["hub.example.org"].key_override = bytes(32)
    net.hubs["hub2.example.org"].role = "active"
    client = make(net, clock)
    with pytest.raises(ProtoError):
        await client.node()  # refused unread (hub_signature)
    await client.node()
    assert client.router.index == 1


async def test_a_pre_m40_hub_counts_as_active() -> None:
    """A hub from before M40 answers without role and epoch: active, epoch 0. (A standby always
    runs M40, and its primary too, since the epoch row replicates from it.)"""
    net, clock = Net(), Clock()
    net.hubs["hub.example.org"].role = None
    net.hubs["hub2.example.org"].role = None
    client = make(net, clock)
    await client.node()
    assert client.router.index == 0 and client.router.epoch == 0


async def test_the_version_rides_in_the_signed_batch_path() -> None:
    net, clock = Net(), Clock()
    s = NetworkSettings.from_env(
        {
            "NETWORK_HUB_URL": PRIMARY,
            "NETWORK_HUB_KEY": KEYS["hub.example.org"],
            "SUCKERPOT_RUNNING_VERSION": "v0.16.0",
        }
    )
    assert s.version == "0.16.0"
    client = make(net, clock, s)
    batch = {"protocol": "spn/1", "batch_id": "AAECAwQFBgcICQoLDA0ODw", "day": "2026-11-27"}
    await client.observations(batch)
    assert net.hubs["hub.example.org"].calls[-1] == "POST /v1/observations?version=0.16.0"
    dev = NetworkSettings.from_env(
        {"NETWORK_HUB_URL": PRIMARY, "NETWORK_HUB_KEY": KEYS["hub.example.org"]}
    )
    assert dev.version is None
    await make(net, clock, dev).observations(batch)
    assert net.hubs["hub.example.org"].calls[-1] == "POST /v1/observations"


# -- the router alone ----------------------------------------------------------------------------


class Probes:
    def __init__(self, **views: HubView | None) -> None:
        self.views = views
        self.calls: list[str] = []

    async def __call__(self, url: str) -> HubView | None:
        self.calls.append(url)
        return self.views[url.split("//")[1].split(".")[0]]


async def test_flapping_doubles_the_wait_before_the_next_return() -> None:
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock)
    probes = Probes(hub=HubView(True, 1), hub2=HubView(False, 1))
    assert await router.base(probes) == PRIMARY
    # Primary fails; standby promoted.
    router.mark_failed(PRIMARY)
    probes.views.update(hub=None, hub2=HubView(True, 2))
    assert await router.base(probes) == STANDBY
    # Primary back and promoted again (epoch 3): return after the first wait.
    probes.views.update(hub=HubView(True, 3), hub2=HubView(False, 3))
    clock.t += RETURN_FIRST_S + 1
    assert await router.base(probes) == PRIMARY
    # It fails again within the flap window: the next return waits twice as long.
    clock.t += FLAP_WINDOW_S / 2
    router.mark_failed(PRIMARY)
    probes.views.update(hub=None, hub2=HubView(True, 4))
    assert await router.base(probes) == STANDBY
    probes.views.update(hub=HubView(True, 5), hub2=HubView(False, 5))
    clock.t += RETURN_FIRST_S + 1
    assert await router.base(probes) == STANDBY  # not yet
    clock.t += RETURN_FIRST_S
    assert await router.base(probes) == PRIMARY


async def test_a_scan_drops_a_hub_behind_the_fence_when_no_hub_meets_it() -> None:
    """The hub in use says active at epoch 1 while a higher epoch (2) is known and the hub that
    holds it is down right now: the node stops calling the old primary and backs off."""
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock)
    probes = Probes(hub=HubView(True, 1), hub2=HubView(False, 1))
    assert await router.base(probes) == PRIMARY
    clock.t += SCAN_FIRST_S + 1
    assert await router.base(probes) == PRIMARY and router.epoch == 1
    # The standby was promoted (epoch 2) and is seen once, then goes down during the next scan;
    # the old primary was never fenced and still claims active at epoch 1.
    probes.views.update(hub2=HubView(False, 2))
    clock.t += SCAN_EVERY_S + 1
    with pytest.raises(NoActiveHub):
        await router.base(probes)
    assert router.current is None and router.max_epoch == 2
    calls = len(probes.calls)
    with pytest.raises(NoActiveHub):  # within the backoff: no probe, no call to the old primary
        await router.base(probes)
    assert len(probes.calls) == calls
    # The promoted standby is back: the node moves there.
    probes.views.update(hub2=HubView(True, 2))
    clock.t += RESELECT_MAX_S
    assert await router.base(probes) == STANDBY


async def test_a_probe_that_raises_only_rules_that_hub_out() -> None:
    router = HubRouter((PRIMARY, STANDBY), clock=Clock())

    async def probe(url: str) -> HubView | None:
        if url == PRIMARY:
            raise RuntimeError("boom")
        return HubView(True, 1)

    router.mark_failed(PRIMARY)
    assert await router.base(probe) == STANDBY

    async def none(url: str) -> HubView | None:
        return None

    router2 = HubRouter((PRIMARY, STANDBY), clock=Clock())
    router2.mark_failed(PRIMARY)
    with pytest.raises(NoActiveHub):
        await router2.base(none)


async def test_a_tie_never_moves_a_node_off_its_hub() -> None:
    """Two hubs claim active at the same epoch (an unfinished promotion elsewhere, or a mistake):
    the node stays where it is, whether it returns, scans or chooses again."""
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock)
    probes = Probes(hub=None, hub2=HubView(True, 2))
    router.mark_failed(PRIMARY)
    assert await router.base(probes) == STANDBY
    probes.views.update(hub=HubView(True, 2))  # the old primary, unfenced, same epoch
    for _ in range(5):
        clock.t += 3 * 3600
        assert await router.base(probes) == STANDBY
    router.mark_failed(STANDBY)  # a hiccup: both still claim epoch 2
    assert await router.base(probes) == STANDBY


async def test_a_rate_limited_probe_keeps_the_hub() -> None:
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock)

    async def limited(url: str) -> HubView | None:
        if url == PRIMARY:
            raise ProbeLimited("rate_limited")
        return HubView(False, 1)

    router.mark_failed(PRIMARY)
    assert await router.base(limited) == PRIMARY  # no 30 minute "no active hub" backoff
    clock.t += SCAN_FIRST_S + 1
    assert await router.base(limited) == PRIMARY
    assert LIMITED.limited and router.max_epoch == 1


async def test_a_signed_rate_limited_probe_is_a_limited_probe() -> None:
    """The hub signs a 429 of /v1/info when the probe carried a nonce: still no statement."""
    net, clock = Net(), Clock()
    client = make(net, clock)
    real = net.handle

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "hub.example.org" and "role=1" in str(request.url):
            return net._reply(request, "hub.example.org", 429, {"error": "rate_limited"})
        return real(request)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    client.router.mark_failed(PRIMARY)  # pretend the primary just failed once
    await client.node()
    assert client.router.index == 0


# -- the fence across restarts (network_hub_epochs) ----------------------------------------------


class Epochs:
    """In-memory stand-in for ``SqlHubEpochs``."""

    def __init__(self, rows: dict[str, int] | None = None, *, broken: bool = False) -> None:
        self.rows = dict(rows or {})
        self.broken = broken
        self.loads = 0
        self.saves: list[tuple[dict[str, int], tuple[str, ...]]] = []

    async def load(self) -> dict[str, int]:
        self.loads += 1
        if self.broken:
            raise RuntimeError("database down")
        return dict(self.rows)

    async def save(self, epochs: dict[str, int], pinned: tuple[str, ...]) -> None:
        self.saves.append((dict(epochs), pinned))
        for k, e in epochs.items():
            self.rows[k] = max(e, self.rows.get(k, 0))
        self.rows = {k: e for k, e in self.rows.items() if k in pinned}


async def test_a_restarted_node_never_uses_an_unfenced_old_primary() -> None:
    """The window the in-memory fence left open: after a restart, an unfenced old primary that
    says active at a lower epoch is not used, not even for the first call."""
    net, clock = Net(), Clock()
    store = Epochs()
    client = make(net, clock)
    await client.router.restore(store, client.settings.hub_keys)
    assert store.loads == 1 and client.router.current == 0  # nothing known: optimistic start
    await client.node()
    net.hubs["hub.example.org"].up = False
    net.hubs["hub2.example.org"].role, net.hubs["hub2.example.org"].epoch = "active", 2
    with pytest.raises(HubUnavailable):
        await client.node()
    await client.node()
    assert store.rows == {KEYS["hub2.example.org"]: 2}  # the optimistic start probed nothing
    # The old primary comes back WITHOUT a fence, active at epoch 1, and the node restarts.
    net.hubs["hub.example.org"].up = True
    net.hubs["hub.example.org"].calls.clear()
    fresh = make(net, clock)
    await fresh.router.restore(store, fresh.settings.hub_keys)
    assert fresh.router.max_epoch == 2 and fresh.router.current is None
    await fresh.node()
    assert fresh.router.index == 1
    assert net.hubs["hub.example.org"].calls == ["GET /v1/info?role=1"]  # probed, never used
    assert net.hubs["hub2.example.org"].calls[-1] == "GET /v1/node"
    assert fresh.router.switches == 0  # choosing at start is not a switch


async def test_a_known_epoch_still_starts_on_a_fresh_primary() -> None:
    net, clock = Net(), Clock()
    store = Epochs({KEYS["hub.example.org"]: 1})
    client = make(net, clock)
    await client.router.restore(store, client.settings.hub_keys)
    await client.node()
    assert client.router.index == 0 and client.router.epoch == 1
    assert net.hubs["hub.example.org"].calls == ["GET /v1/info?role=1", "GET /v1/node"]


async def test_an_epoch_of_a_key_that_is_no_longer_pinned_is_ignored_and_dropped() -> None:
    """A release that drops a (leaked) key also drops the epoch it claimed."""
    net, clock = Net(), Clock()
    gone = sign.node_key(sign.public_key_of(bytes(range(96, 128))))
    store = Epochs({gone: 99, KEYS["hub.example.org"]: 1})
    client = make(net, clock)
    await client.router.restore(store, client.settings.hub_keys)
    assert client.router.max_epoch == 1 and client.router.key_epochs == {KEYS["hub.example.org"]: 1}
    net.hubs["hub.example.org"].epoch = 2  # a later promotion raises the fence: saved
    await client.node()
    assert store.saves and store.saves[-1][1] == client.settings.hub_keys
    assert store.rows == {KEYS["hub.example.org"]: 2, KEYS["hub2.example.org"]: 1}


async def test_one_hub_never_loads_or_saves_the_fence() -> None:
    net, clock = Net(), Clock()
    s = NetworkSettings.from_env(
        {"NETWORK_HUB_URL": PRIMARY, "NETWORK_HUB_KEY": KEYS["hub.example.org"]}
    )
    store = Epochs({KEYS["hub.example.org"]: 5})
    client = make(net, clock, s)
    await client.router.restore(store, s.hub_keys)
    await client.node()
    assert store.loads == 0 and store.saves == []
    assert net.hubs["hub.example.org"].calls == ["GET /v1/node"]


async def test_a_fence_that_cannot_be_loaded_means_probing_first() -> None:
    net, clock = Net(), Clock()
    store = Epochs({KEYS["hub2.example.org"]: 2}, broken=True)
    client = make(net, clock)
    await client.router.restore(store, client.settings.hub_keys)
    assert client.router.current is None and not client.router.restored
    await client.node()  # probes both: the primary is the active one
    assert net.hubs["hub.example.org"].calls == ["GET /v1/info?role=1", "GET /v1/node"]
    store.broken = False
    await client.router.restore(store, client.settings.hub_keys)  # the next cycle tries again
    assert client.router.restored and store.loads == 2 and client.router.max_epoch == 2
    # The hub in use (epoch 1) is behind the loaded fence: the next call chooses again, and no
    # listed hub meets it, so nothing is sent anywhere.
    with pytest.raises(HubUnavailable):
        await client.node()
    assert net.hubs["hub.example.org"].calls[-1] == "GET /v1/info?role=1"


async def test_a_saving_failure_keeps_the_fence_in_memory_and_retries() -> None:
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock, sleep=no_sleep)
    store = Epochs()
    calls = {"n": 0}
    real_save = store.save

    async def flaky(epochs: dict[str, int], pinned: tuple[str, ...]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("busy")
        await real_save(epochs, pinned)

    store.save = flaky  # type: ignore[method-assign]
    await router.restore(store, (KEYS["hub.example.org"], KEYS["hub2.example.org"]))
    probes = Probes(hub=HubView(True, 3, key=KEYS["hub.example.org"]), hub2=None)
    router.mark_failed(PRIMARY)
    assert await router.base(probes) == PRIMARY
    assert router.max_epoch == 3 and store.rows == {}
    assert await router.base(probes) == PRIMARY  # no probe due, but the save is retried
    assert store.rows == {KEYS["hub.example.org"]: 3}


async def test_with_a_known_epoch_a_rate_limited_probe_is_not_a_blind_choice() -> None:
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock, sleep=no_sleep)
    await router.restore(Epochs({KEYS["hub2.example.org"]: 2}), tuple(KEYS.values()))

    async def limited(url: str) -> HubView | None:
        raise ProbeLimited("rate_limited")

    with pytest.raises(NoActiveHub):
        await router.base(limited)
    assert router.current is None


async def test_the_snapshot_names_the_hub_in_use_and_the_last_switch() -> None:
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock, wall=lambda: 1_764_320_000.0)
    snap = router.snapshot()
    assert snap["slot"] == "primary" and snap["host"] == "hub.example.org"
    assert snap["switched_at"] is None and snap["hosts"] == ["hub.example.org", "hub2.example.org"]
    probes = Probes(hub=HubView(True, 1), hub2=HubView(False, 1))
    assert await router.base(probes) == PRIMARY
    router.mark_failed(PRIMARY)
    probes.views.update(hub=None, hub2=HubView(True, 2))
    assert await router.base(probes) == STANDBY
    snap = router.snapshot()
    assert snap == {
        "index": 2, "slot": "standby", "host": "hub2.example.org",
        "hosts": ["hub.example.org", "hub2.example.org"], "epoch": 2, "max_epoch": 2,
        "switches": 1, "switched_at": 1_764_320_000.0, "fence_unknown": False,
        "reported": [
            {"host": "hub.example.org", "state": "none", "epoch": 0},
            {"host": "hub2.example.org", "state": "active", "epoch": 2},
        ],
    }  # fmt: skip


def test_the_status_command_checks_the_hub_in_use_it_prints() -> None:
    from ingest.network.cli import hub_in_use

    s = two_hub_settings()
    assert hub_in_use({}, s) is None  # an older ingest: no detail yet
    good = {
        "index": 2,
        "epoch": 2,
        "max_epoch": 2,
        "switches": 1,
        "switched_at": "2026-11-28T08:00:00Z",
    }
    assert hub_in_use({"hub_router": good}, s) == {
        "slot": "standby", "host": "hub2.example.org", "index": 2, "hubs": 2, "epoch": 2,
        "max_epoch": 2, "switches": 1, "switched_at": "2026-11-28T08:00:00+00:00",
        "fence_unknown": False, "reported": [None, None],
    }  # fmt: skip
    odd = {"index": True, "epoch": -1, "switches": "x", "switched_at": 5, "host": "evil"}
    assert hub_in_use({"hub_router": odd}, s) == {
        "slot": None, "host": None, "index": None, "hubs": 2, "epoch": 0, "max_epoch": 0,
        "switches": 0, "switched_at": None, "fence_unknown": False, "reported": [None, None],
    }  # fmt: skip


# -- security review follow-ups ----------------------------------------------------------------


async def test_an_answer_signed_by_one_key_cannot_raise_the_fence_of_another() -> None:
    """A (leaked) pinned key A signs an answer that names hub_key B with a huge epoch: the answer
    is ignored, B's row is never raised, and the fence does not move."""
    net, clock = Net(), Clock()
    evil = net.hubs["hub2.example.org"]
    evil.role, evil.epoch, evil.claim_key = "active", 2**31 - 1, KEYS["hub.example.org"]
    store = Epochs({KEYS["hub.example.org"]: 1})
    client = make(net, clock)
    await client.router.restore(store, client.settings.hub_keys)
    await client.node()
    assert client.router.index == 0 and client.router.max_epoch == 1
    assert store.rows == {KEYS["hub.example.org"]: 1}
    assert client.router.last_views[1] == {"host": "hub2.example.org", "state": "none", "epoch": 0}


async def test_an_unreadable_fence_never_takes_a_rate_limited_hub_blindly() -> None:
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock, sleep=no_sleep)
    await router.restore(Epochs(broken=True), tuple(KEYS.values()))
    assert router.fence_unknown and router.max_epoch == 0

    async def limited(url: str) -> HubView | None:
        raise ProbeLimited("rate_limited")

    with pytest.raises(NoActiveHub):
        await router.base(limited)
    assert router.snapshot()["fence_unknown"] is True


async def test_rate_limits_alone_retry_within_five_minutes_and_the_start_is_spread() -> None:
    clock = Clock()
    SLEPT.clear()
    router = HubRouter((PRIMARY, STANDBY), clock=clock, sleep=no_sleep)
    await router.restore(Epochs({KEYS["hub2.example.org"]: 2}), tuple(KEYS.values()))

    async def limited(url: str) -> HubView | None:
        raise ProbeLimited("rate_limited")

    for _ in range(8):  # the doubling backoff would reach 30 minutes; rate limits stop at ~5
        with pytest.raises(NoActiveHub):
            await router.base(limited)
        assert router._reselect_at - clock.t <= RESELECT_LIMITED_MAX_S * 1.2
        clock.t = router._reselect_at
    assert len(SLEPT) == 1 and 0.0 <= SLEPT[0] <= START_JITTER_S  # only the first round waits
    reported = router.snapshot()["reported"]
    assert reported == [
        {"host": "hub.example.org", "state": "limited", "epoch": 0},
        {"host": "hub2.example.org", "state": "limited", "epoch": 0},
    ]


async def test_only_raised_keys_are_saved() -> None:
    """A row the owner reset is not written back by a later save of another key."""
    clock = Clock()
    router = HubRouter((PRIMARY, STANDBY), clock=clock, sleep=no_sleep)
    store = Epochs({KEYS["hub.example.org"]: 1, KEYS["hub2.example.org"]: 1})
    await router.restore(store, tuple(KEYS.values()))
    store.rows.pop(KEYS["hub.example.org"])  # `cli hub-epochs reset --key` while ingest runs
    probes = Probes(
        hub=HubView(False, 1, key=KEYS["hub.example.org"]),
        hub2=HubView(True, 2, key=KEYS["hub2.example.org"]),
    )
    assert await router.base(probes) == STANDBY
    assert store.saves[-1][0] == {KEYS["hub2.example.org"]: 2}
    assert store.rows == {KEYS["hub2.example.org"]: 2}


def test_the_status_command_passes_what_each_hub_reported() -> None:
    from ingest.network.cli import hub_in_use

    raw = {
        "index": None, "epoch": 0, "max_epoch": 3, "fence_unknown": False,
        "reported": [{"host": "x", "state": "active", "epoch": 2}, {"state": "weird"}, "junk"],
    }  # fmt: skip
    out = hub_in_use({"hub_router": raw}, two_hub_settings())
    assert out is not None and out["slot"] is None and out["max_epoch"] == 3
    assert out["reported"] == [{"host": "hub.example.org", "state": "active", "epoch": 2}, None]
    assert out["fence_unknown"] is False
