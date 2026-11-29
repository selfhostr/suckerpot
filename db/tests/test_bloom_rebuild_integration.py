"""The legacy bloom index rebuild (suckerpot_db.bloom_rebuild), against a real TimescaleDB.

A side database is created at TimescaleDB 2.23 (the last version with the build-dependent bloom
hash), with an ``events`` hypertable shaped like SuckerPot's (btree indexes on ``session_id`` and
``src_ip``, segmented by sensor) and compressed chunks. After the extension update, those chunks
carry legacy filters that queries ignore; apply_bloom_rebuild() must schedule the job, each run
must rebuild one chunk without changing the data, and the job must go once none is left.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from suckerpot_db.bloom_rebuild import PROC, apply_bloom_rebuild, legacy_chunks
from suckerpot_db.engine import database_url_from_env
from suckerpot_db.extension import connect_args, parse_version, update_timescaledb

pytestmark = pytest.mark.integration

SIDE = "suckerpot_bloom_it"
DAYS = 4


async def _admin() -> asyncpg.Connection:
    return await asyncpg.connect(**{**connect_args(os.environ), "database": "postgres"})


@pytest.fixture
async def legacy_db() -> AsyncIterator[dict[str, str]]:
    admin = await _admin()
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SIDE}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{SIDE}" TEMPLATE template0')
        versions = [
            r[0]
            for r in await admin.fetch(
                "SELECT version FROM pg_available_extension_versions WHERE name = 'timescaledb'"
            )
        ]
    finally:
        await admin.close()
    legacy = sorted(
        (v for v in versions if (p := parse_version(v)) is not None and p < (2, 24, 0)),
        key=lambda v: parse_version(v) or (),
        reverse=True,
    )
    env = {**os.environ, "POSTGRES_DB": SIDE}
    chosen = ""
    for version in legacy[:20]:  # the newest one whose library the image ships
        conn = await asyncpg.connect(**connect_args(env))
        try:
            await conn.execute(f"CREATE EXTENSION timescaledb VERSION '{version}'")
            chosen = version
            break
        except asyncpg.PostgresError:
            continue
        finally:
            await conn.close()
    if not chosen:
        pytest.skip("the db image ships no TimescaleDB version older than 2.24")
    try:
        yield env
    finally:
        admin = await _admin()
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{SIDE}" WITH (FORCE)')
        finally:
            await admin.close()


async def _apply(env: dict[str, str]) -> int | None:
    engine = create_async_engine(database_url_from_env(env))
    try:
        async with engine.begin() as conn:
            return await conn.run_sync(apply_bloom_rebuild)
    finally:
        await engine.dispose()


async def _left(env: dict[str, str]) -> int | None:
    engine = create_async_engine(database_url_from_env(env))
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(legacy_chunks)
    finally:
        await engine.dispose()


async def _setup(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "CREATE TABLE system_status (key text PRIMARY KEY, value jsonb NOT NULL, "
        "updated_at timestamptz NOT NULL DEFAULT now())"
    )
    await conn.execute(
        "CREATE TABLE events (ts timestamptz NOT NULL, sensor text NOT NULL, "
        "session_id text NOT NULL, src_ip inet NOT NULL)"
    )
    await conn.execute(
        "SELECT create_hypertable('events', 'ts', chunk_time_interval => INTERVAL '1 day')"
    )
    await conn.execute("CREATE INDEX ON events (session_id, ts)")
    await conn.execute("CREATE INDEX ON events (src_ip, ts DESC)")
    await conn.execute(
        "INSERT INTO events SELECT now() - interval '1 day' - g * interval '1 minute', "
        "'s' || (g % 3), 'sess' || (g / 10), "
        "('192.0.2.' || (g % 250))::inet FROM generate_series(1, $1) g",
        DAYS * 1440,
    )
    await conn.execute(
        "ALTER TABLE events SET (timescaledb.compress, timescaledb.compress_segmentby = 'sensor', "
        "timescaledb.compress_orderby = 'ts DESC')"
    )
    await conn.execute("SELECT compress_chunk(c) FROM show_chunks('events') c")


async def test_rebuilds_legacy_chunks_one_per_run(legacy_db: dict[str, str]) -> None:
    env = legacy_db
    args = connect_args(env)
    conn = await asyncpg.connect(**args)
    try:
        await _setup(conn)
        before = await conn.fetchval("SELECT count(*) FROM events")
        sessions = await conn.fetchval("SELECT count(*) FROM events WHERE session_id = 'sess42'")
    finally:
        await conn.close()
    # Before the update the filters are still read: nothing to do.
    assert await _left(env) is None
    assert await _apply(env) is None

    assert await update_timescaledb(env) is not None
    chunks = await _left(env)
    assert chunks is not None and chunks >= DAYS

    assert await _apply(env) == chunks
    conn = await asyncpg.connect(**args)
    try:
        job = await conn.fetchval(
            "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = $1", PROC
        )
        assert job is not None
        # Idempotent: a second migrate keeps one job.
        await conn.close()
        assert await _apply(env) == chunks
        conn = await asyncpg.connect(**args)
        jobs = await conn.fetch(
            "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = $1", PROC
        )
        assert len(jobs) == 1
        job = jobs[0][0]

        # While the disk guard trims, a run does nothing.
        await conn.execute(
            "INSERT INTO system_status (key, value) VALUES ('disk_guard', '{\"active\": true}')"
        )
        await conn.execute("CALL run_job($1)", job)
        assert await _left(env) == chunks
        await conn.execute("DELETE FROM system_status")

        await conn.execute("CALL run_job($1)", job)
        assert await _left(env) == chunks - 1
        for _ in range(chunks - 1):
            await conn.execute("CALL run_job($1)", job)
        assert await _left(env) == 0
        # Nothing left: the job turned itself off.
        await conn.execute("CALL run_job($1)", job)
        assert (
            await conn.fetchval(
                "SELECT scheduled FROM timescaledb_information.jobs WHERE job_id = $1", job
            )
            is False
        )
        # The data is unchanged, and the new filters are used by a lookup.
        assert await conn.fetchval("SELECT count(*) FROM events") == before
        assert (
            await conn.fetchval("SELECT count(*) FROM events WHERE session_id = 'sess42'")
            == sessions
        )
        plan = "\n".join(
            r[0]
            for r in await conn.fetch(
                "EXPLAIN SELECT count(*) FROM events WHERE session_id = 'sess42'"
            )
        )
        assert "bloom1_contains" in plan
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM timescaledb_information.chunks "
                "WHERE hypertable_name = 'events' AND NOT is_compressed"
            )
            == 0
        )
    finally:
        await conn.close()
    # The next migrate removes the job and the procedure.
    assert await _apply(env) == 0
    conn = await asyncpg.connect(**args)
    try:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM timescaledb_information.jobs WHERE proc_name = $1", PROC
            )
            == 0
        )
        assert await conn.fetchval("SELECT to_regproc($1)", PROC) is None
    finally:
        await conn.close()
