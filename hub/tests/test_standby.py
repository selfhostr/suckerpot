"""Hub fallback (design M40): the standby role, the promotion fence and the node versions.

A replica cannot be built inside this test database, so the standby is the fenced one
(``HUB_ROLE=standby``): the same code path as a replica (``RoleState.standby``) without the
recovery check, which ``test_role_state`` covers.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text

from hub import worker
from hub.standby import RoleState

from .conftest import Env
from .helpers import NodeClient, batch, source
from .test_members import Cli

pytestmark = pytest.mark.integration

DAY = "2026-10-31"


async def _count(env: Env, sql: str, **params: Any) -> int:
    async with env.owner.connect() as conn:
        return int((await conn.execute(text(sql), params)).scalar_one())


async def standby_of(env_factory: Any, active: Env) -> Env:
    """A second hub process on the same database, fenced as a standby."""
    built: Env = await env_factory(role="standby")
    built.clock.current = active.clock.current
    return built


def as_node(env: Env, node: NodeClient) -> NodeClient:
    return NodeClient(env.http, env.clock, env.hub_key, private=node.private)


def test_role_state() -> None:
    replica = RoleState(in_recovery=True, fenced=False, epoch=2, promoted_at=None)
    assert replica.standby and replica.role == "standby" and replica.why == "replica"
    fenced = RoleState(in_recovery=False, fenced=True, epoch=2, promoted_at=None)
    assert fenced.standby and fenced.why == "fenced"
    primary = RoleState(in_recovery=False, fenced=False, epoch=1, promoted_at=None)
    assert not primary.standby and primary.role == "active" and primary.why == "primary"


async def test_info_carries_the_role_only_when_asked(env: Env) -> None:
    plain = await env.client.unsigned("GET", "/v1/info")
    assert plain.status == 200 and plain.signature_ok
    assert "role" not in plain.json and "epoch" not in plain.json  # older nodes refuse them
    asked = await env.client.unsigned("GET", "/v1/info?role=1")
    assert asked.signature_ok and asked.json["role"] == "active" and asked.json["epoch"] == 1


async def test_a_standby_refuses_every_write_with_a_signed_error(
    env: Env, env_factory: Any
) -> None:
    (member,) = await env.enrolled()
    sb = await standby_of(env_factory, env)
    node = as_node(sb, member)
    info = await sb.client.unsigned("GET", "/v1/info?role=1")
    assert info.json["role"] == "standby" and info.signature_ok
    nonces = await _count(env, "SELECT count(*) FROM nonces")
    sb.clock.advance(days=1)
    # Reads are served, without any write (no nonce, no last_active_day).
    got = await node.call("GET", "/v1/node")
    assert got.status == 200 and got.signature_ok and got.json["fingerprint"] == member.fingerprint
    assert (await node.call("GET", "/v1/network")).status == 200
    assert await _count(env, "SELECT count(*) FROM nonces") == nonces
    assert await _count(env, "SELECT count(*) FROM nodes WHERE last_active_day > :d",
                        d=env.clock().date()) == 0  # fmt: skip
    # Writes get a signed hub_standby, and nothing is stored.
    for method, path, body in (
        ("POST", "/v1/observations", batch(DAY, sources=[source("198.51.100.23")])),
        ("GET", "/v1/targets?limit=10", None),
        ("PATCH", "/v1/node", {"protocol": "spn/1", "show_country": False}),
        ("DELETE", "/v1/node", None),
        ("POST", "/v1/reveals", {"protocol": "spn/1", "items": []}),
    ):
        reply = await node.call(method, path, body)
        assert (reply.status, reply.error, reply.signature_ok) == (503, "hub_standby", True), path
    assert await _count(env, "SELECT count(*) FROM batches") == 0
    assert await _count(env, "SELECT count(*) FROM nodes") == 1
    # A key the (possibly lagging) standby does not know: hub_standby, never unknown_node.
    stranger = await sb.node().call("GET", "/v1/node")
    assert (stranger.error, stranger.signature_ok) == ("hub_standby", True)
    # Enrolment is refused too, with a signed answer bound to the request.
    ch = await sb.node().unsigned(
        "POST", "/v1/enrol/challenge", {"protocol": "spn/1", "node_key": sb.node().key}
    )
    assert (ch.status, ch.error, ch.signature_ok) == (503, "hub_standby", True)
    assert await _count(env, "SELECT count(*) FROM enrol_challenges") == 0
    # A bad signature is still an unsigned refusal: never a statement by the hub.
    forged = await node.call("GET", "/v1/node", forge_with=bytes(32))
    assert forged.error == "bad_signature" and not forged.has_signature


async def test_requests_signed_before_a_promotion_are_refused(env: Env) -> None:
    (member,) = await env.enrolled()
    promoted = env.clock()
    async with env.owner.begin() as conn:
        await conn.execute(
            text("UPDATE hub_epoch SET epoch = 2, promoted_at = :t"), {"t": promoted}
        )
    try:
        env.ctx.role.set(None)  # read the role again now
        old = await member.call("GET", "/v1/node", timestamp=int(promoted.timestamp()) - 60)
        assert old.error == "stale_timestamp"
        env.clock.advance(seconds=1)
        assert (await member.call("GET", "/v1/node")).status == 200
        info = await env.client.unsigned("GET", "/v1/info?role=1")
        assert info.json["epoch"] == 2
    finally:
        async with env.owner.begin() as conn:
            await conn.execute(text("UPDATE hub_epoch SET epoch = 1, promoted_at = NULL"))


async def test_the_node_version_is_stored_and_listed(env: Env) -> None:
    a, b, c = await env.enrolled(3)
    ok = await a.call("POST", "/v1/observations?version=0.16.0", batch(DAY))
    assert ok.status == 200, ok.json
    # A malformed value is ignored, never an error; no value leaves the column alone.
    assert (await b.call("POST", "/v1/observations?version=dev;x", batch(DAY))).status == 200
    assert (await c.call("POST", "/v1/observations", batch(DAY))).status == 200
    async with env.owner.connect() as conn:
        result = await conn.execute(
            text("SELECT substr(encode(sha256(pubkey), 'hex'), 1, 8), software FROM nodes")
        )
        rows = {str(fp): software for fp, software in result.all()}
    assert rows == {a.fingerprint: "0.16.0", b.fingerprint: None, c.fingerprint: None}
    cli = Cli(env)
    assert await cli("node", "list") == 0
    assert cli.lines[0].split("\t")[5] == "version"
    line = next(x for x in cli.lines if x.startswith(a.fingerprint))
    assert line.split("\t")[4:6] == [DAY, "0.16.0"]
    assert await cli("status") == 0
    assert cli.lines[0] == "role: active (primary)"
    assert any(x.startswith("node versions: ") and "0.16.0 1" in x for x in cli.lines)


async def test_promote_refuses_a_hub_that_is_not_a_replica(env: Env, env_factory: Any) -> None:
    cli = Cli(env, answer="promote")
    assert await cli("promote") == 1
    assert "already the active hub" in cli.lines[0]
    fenced = await standby_of(env_factory, env)
    cli = Cli(fenced, answer="promote")
    assert await cli("promote", "--yes") == 1
    assert "rebuilt as a replica" in cli.lines[0]
    assert await cli("status") == 0
    assert cli.lines[0] == "role: standby (fenced)"
    assert await _count(env, "SELECT epoch FROM hub_epoch") == 1


async def test_the_worker_does_nothing_on_a_standby(env: Env, env_factory: Any) -> None:
    sb = await standby_of(env_factory, env)
    ctx = worker.WorkerContext(settings=sb.settings, sessionmaker=sb.worker, clock=sb.clock)
    report = await worker.run_cycle(ctx)
    assert report.standby and report.steps == {} and report.failed == []
    assert await _count(env, "SELECT count(*) FROM worker_state") == 0  # not even a heartbeat
    assert await worker.healthy(ctx)
    active = worker.WorkerContext(settings=env.settings, sessionmaker=env.worker, clock=env.clock)
    assert not await worker.healthy(active)  # no heartbeat yet on the active hub
    assert not (await worker.run_cycle(active)).standby
    assert await worker.healthy(active)


async def test_a_standby_admin_write_says_so(env: Env) -> None:
    """A write that a read-only replica refuses gets a plain message, not a traceback."""
    cli = Cli(env)
    async with env.owner.begin() as conn:
        await conn.execute(text("ALTER ROLE hub_worker SET default_transaction_read_only = on"))
    try:
        env.worker.kw["bind"].sync_engine.dispose()  # new connections pick the setting up
        assert await cli("never", "add", "198.51.100.200", "--note", "x") == 1
        assert cli.lines == [
            "this hub is a standby (its database is a read-only replica): run it on the active hub"
        ]
    finally:
        async with env.owner.begin() as conn:
            await conn.execute(text("ALTER ROLE hub_worker RESET default_transaction_read_only"))
        env.worker.kw["bind"].sync_engine.dispose()
