"""The TimescaleDB extension update of migrate, against a real TimescaleDB (throwaway database).

A side database is created at an OLDER extension version that the db image still ships, with a
hypertable and a connected session that has the old library loaded (like ingest during an
update). update_timescaledb() must bring it to the image's default version, keep the data, end
that session, and do nothing on a second run.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import asyncpg  # type: ignore[import-untyped]
import pytest

from suckerpot_db.extension import connect_args, is_older, read_versions, update_timescaledb

pytestmark = pytest.mark.integration

SIDE = "suckerpot_tsext_it"


async def _admin() -> asyncpg.Connection:
    return await asyncpg.connect(**{**connect_args(os.environ), "database": "postgres"})


@pytest.fixture
async def old_db() -> AsyncIterator[tuple[dict[str, str], str]]:
    admin = await _admin()
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SIDE}" WITH (FORCE)')
        # template0: template1 of the image already holds the extension at its default version.
        await admin.execute(f'CREATE DATABASE "{SIDE}" TEMPLATE template0')
        default = await admin.fetchval(
            "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'"
        )
        versions = [
            r[0]
            for r in await admin.fetch(
                "SELECT version FROM pg_available_extension_versions WHERE name = 'timescaledb'"
            )
        ]
    finally:
        await admin.close()
    older = sorted(
        (v for v in versions if is_older(v, default)),
        key=lambda v: tuple(int(p) for p in v.split(".")),
        reverse=True,
    )
    env = {**os.environ, "POSTGRES_DB": SIDE}
    chosen = ""
    # The newest older version whose library the image ships (the SQL scripts of versions
    # without a library are listed too, as upgrade paths).
    for version in older[:40]:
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
        pytest.skip("the db image ships no older TimescaleDB version")
    try:
        yield env, chosen
    finally:
        admin = await _admin()
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{SIDE}" WITH (FORCE)')
        finally:
            await admin.close()


async def test_update_from_an_older_version(old_db: tuple[dict[str, str], str]) -> None:
    env, old = old_db
    args = connect_args(env)
    setup = await asyncpg.connect(**args)
    try:
        await setup.execute("CREATE TABLE ev (ts timestamptz NOT NULL, v int)")
        await setup.execute("SELECT create_hypertable('ev', 'ts')")
        await setup.execute(
            "INSERT INTO ev SELECT now() - i * interval '1 day', i FROM generate_series(1, 50) i"
        )
    finally:
        await setup.close()
    versions = await read_versions(args)
    assert versions is not None
    assert versions[0] == old
    default = versions[1]

    # A service session with the old library loaded, idle in the database.
    service = await asyncpg.connect(**args)
    assert await service.fetchval("SELECT count(*) FROM ev") == 50

    assert await update_timescaledb(env) == (old, default)

    assert await read_versions(args) == (default, default)
    with pytest.raises((asyncpg.InterfaceError, asyncpg.PostgresError)):
        await service.fetchval("SELECT 1")
    await service.close()
    after = await asyncpg.connect(**args)
    try:
        assert await after.fetchval("SELECT count(*) FROM ev") == 50
        assert (
            await after.fetchval(
                "SELECT count(*) FROM timescaledb_information.hypertables "
                "WHERE hypertable_name = 'ev'"
            )
            == 1
        )
    finally:
        await after.close()
    # Nothing left to do.
    assert await update_timescaledb(env) is None
