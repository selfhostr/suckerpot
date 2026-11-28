"""Hub fallback (design M40): the standby role, the promotion fence and the node versions.

A replica cannot be built inside this test database, so the standby is the fenced one
(``HUB_ROLE=standby``): the same code path as a replica (``RoleState.standby``) without the
recovery check, which ``test_role_state`` covers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from hub import admin, worker
from hub.standby import CURRENT_TIMELINE_SQL, RoleState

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


class OwnerCli(Cli):
    """The CLI with owner sessions, for promote and epoch bump."""

    async def __call__(self, *argv: str) -> int:
        self.lines.clear()
        return await admin.run(
            list(argv),
            sessionmaker=self.env.worker,
            out=self.lines.append,
            actor="op",
            settings=self.env.settings,
            ask=self._ask,
            owner=async_sessionmaker(self.env.owner, expire_on_commit=False),
        )


async def reset_epoch(env: Env) -> None:
    async with env.owner.begin() as conn:
        await conn.execute(
            text(
                "UPDATE hub_epoch SET epoch = 1, promoted_at = NULL, "
                f"timeline = {CURRENT_TIMELINE_SQL}"
            )
        )
    env.ctx.role.set(None)


def test_role_state() -> None:
    replica = RoleState(in_recovery=True, fenced=False, epoch=2, promoted_at=None)
    assert replica.standby and replica.role == "standby" and replica.why == "replica"
    fenced = RoleState(in_recovery=False, fenced=True, epoch=2, promoted_at=None)
    assert fenced.standby and fenced.why == "fenced"
    primary = RoleState(in_recovery=False, fenced=False, epoch=1, promoted_at=None)
    assert not primary.standby and primary.role == "active" and primary.why == "primary"
    unfinished = RoleState(
        in_recovery=False, fenced=False, epoch=1, promoted_at=None, timeline_ok=False
    )
    assert unfinished.standby and unfinished.why == "unfinished promotion"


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
        # A node whose clock runs ahead could have signed before the promotion: the whole skew
        # window after it is refused, then requests pass again.
        env.clock.advance(seconds=60)
        assert (await member.call("GET", "/v1/node")).error == "stale_timestamp"
        env.clock.advance(seconds=241)
        assert (await member.call("GET", "/v1/node")).status == 200
        info = await env.client.unsigned("GET", "/v1/info?role=1")
        assert info.json["epoch"] == 2
    finally:
        await reset_epoch(env)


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
    # The fleet view per version: newest first, a release before its candidate, none last.
    rc = await b.call("POST", "/v1/observations?version=0.16.0-rc.1", batch("2026-10-30"))
    assert rc.status == 200, rc.json
    assert await cli("node", "list", "--versions") == 0
    assert cli.lines[0] == "version\tnodes\tactive\tdormant" and len(cli.lines) == 5
    assert [x.split("\t")[:2] for x in cli.lines[1:4]] == [
        ["0.16.0", "1"], ["0.16.0-rc.1", "1"], ["-", "1"]
    ]  # fmt: skip
    assert all(int(n) == int(a) + int(d) for _, n, a, d in (x.split("\t") for x in cli.lines[1:4]))
    assert cli.lines[4].startswith("3 node(s), ")
    assert not any(x.startswith(a.fingerprint) for x in cli.lines)


async def test_promote_refuses_a_hub_that_is_not_a_replica(env: Env, env_factory: Any) -> None:
    cli = OwnerCli(env, answer="promote")
    assert await cli("promote") == 1
    assert "already the active hub" in cli.lines[0]
    fenced = await standby_of(env_factory, env)
    cli = OwnerCli(fenced, answer="promote")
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


async def test_an_unfinished_promotion_is_a_standby_until_promote_finishes_it(env: Env) -> None:
    """The database left recovery, but the epoch row names another timeline (pg_promote still
    running, or a crash before the bump): the hub must not act as active with the epoch of the
    primary it was copied from. promote finishes the bump."""
    (member,) = await env.enrolled()
    async with env.owner.begin() as conn:
        await conn.execute(text("UPDATE hub_epoch SET timeline = timeline + 1000"))
    env.ctx.role.set(None)
    try:
        info = await env.client.unsigned("GET", "/v1/info?role=1")
        assert (info.json["role"], info.json["epoch"]) == ("standby", 1)
        batch_reply = await member.call("POST", "/v1/observations", batch(DAY))
        assert batch_reply.error == "hub_standby" and batch_reply.signature_ok
        cli = OwnerCli(env)
        assert await cli("status") == 0
        assert cli.lines[0] == "role: standby (unfinished promotion)"
        assert await cli("never", "add", "198.51.100.200") == 1  # mutating: refused
        assert await cli("promote", "--yes") == 0
        assert "a promotion is unfinished" in cli.lines[0]
        assert cli.lines[-2] == "promoted: this hub is now the active hub, epoch 2"
        env.ctx.role.set(None)
        info = await env.client.unsigned("GET", "/v1/info?role=1")
        assert (info.json["role"], info.json["epoch"]) == ("active", 2)
        assert await cli("promote", "--yes") == 1  # idempotent: nothing left to finish
        assert await _count(env, "SELECT epoch FROM hub_epoch") == 2
    finally:
        await reset_epoch(env)


async def test_epoch_bump_after_a_restore(env: Env, env_factory: Any) -> None:
    cli = OwnerCli(env, answer="bump")
    try:
        assert await cli("epoch", "bump") == 0
        assert cli.lines[-1] == "epoch is now 2"
        assert await _count(env, "SELECT count(*) FROM hub_audit WHERE action = 'hub.epoch_bump'")
        fenced = OwnerCli(await standby_of(env_factory, env), answer="bump")
        assert await fenced("epoch", "bump") == 1
        assert await _count(env, "SELECT epoch FROM hub_epoch") == 2
    finally:
        await reset_epoch(env)


async def test_hub_worker_can_neither_promote_nor_raise_the_epoch(env: Env) -> None:
    for sql in ("UPDATE hub_epoch SET epoch = 99", "SELECT pg_promote(false, 1)"):
        async with env.worker() as session:
            with pytest.raises(DBAPIError):
                await session.execute(text(sql))
            await session.rollback()
    assert await _count(env, "SELECT epoch FROM hub_epoch") == 1


async def test_a_fenced_hub_refuses_every_mutating_admin_command(
    env: Env, env_factory: Any
) -> None:
    fenced = await standby_of(env_factory, env)
    cli = Cli(fenced)
    argv: tuple[str, ...]
    for argv in (
        ("never", "add", "198.51.100.200"),
        ("feeds", "rebuild"),
        ("reports", "approve", "1"),
        ("node", "expire", "0123abcd", "--yes"),
    ):
        assert await cli(*argv) == 1, argv
        assert cli.lines == ["this hub is a standby (fenced): run it on the active hub"], argv
    for argv in (("never", "list"), ("node", "list"), ("feeds", "status"), ("stats",)):
        assert await cli(*argv) == 0, argv
    assert await _count(env, "SELECT count(*) FROM never_list WHERE value = '198.51.100.200'") == 0


async def test_a_standby_worker_takes_the_feed_index_off_the_site(
    env: Env, env_factory: Any, tmp_path: Path
) -> None:
    for name in ("index.json", "index.json.gz", "index.json.minisig", "inbound.txt"):
        (tmp_path / name).write_text("x")
    sb: Env = await env_factory(role="standby", feed_dir=str(tmp_path))
    ctx = worker.WorkerContext(settings=sb.settings, sessionmaker=sb.worker, clock=sb.clock)
    assert (await worker.run_cycle(ctx)).standby
    assert sorted(p.name for p in tmp_path.iterdir()) == ["inbound.txt"]  # noqa: ASYNC240


async def test_role_probes_have_their_own_rate_bucket(env_factory: Any) -> None:
    env: Env = await env_factory(unsigned_per_min=2)
    for _ in range(2):
        assert (await env.client.unsigned("GET", "/v1/info")).status == 200
    assert (await env.client.unsigned("GET", "/v1/info")).error == "rate_limited"
    for _ in range(10):  # nodes behind one VPN exit still see the role
        assert (await env.client.unsigned("GET", "/v1/info?role=1")).status == 200
