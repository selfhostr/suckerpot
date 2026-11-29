"""Keep the TimescaleDB extension at the version the db image ships.

The db image carries the libraries of many older TimescaleDB versions, so a database keeps
running at the extension version it was created with after the image moved on. Nothing updates
it by itself: ``ALTER EXTENSION timescaledb UPDATE`` has to run. A node left behind cannot be
restored on a fresh host once its version is no longer shipped, and misses the fixes of every
newer version.

TimescaleDB's rules for the update: it must be the FIRST statement of a new session (any earlier
statement loads the old library into that session), run by a superuser or the extension owner,
and no other session should hold locks on its catalog. So:

1. a first session reads the installed and the default version; when the installed one is not
   older, nothing happens. Otherwise it ends the other sessions of the database (the services
   reconnect; ingest acknowledges events only after its commit, so nothing is lost) and closes;
2. a fresh session sends ``ALTER EXTENSION timescaledb UPDATE`` as its first and only
   statement, with a lock timeout given at connection time (not as a statement) so that a lock
   it cannot get makes it fail instead of hanging. It is retried a few times.

The update is one transaction: when it fails, the extension stays at its old version.

asyncpg is used directly: SQLAlchemy runs its own queries when a connection opens.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from typing import Any

import asyncpg  # type: ignore[import-untyped]

VERSIONS_SQL = (
    "SELECT e.extversion, a.default_version FROM pg_extension e "
    "JOIN pg_available_extensions a ON a.name = e.extname WHERE e.extname = 'timescaledb'"
)
TERMINATE_SQL = (
    "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
)
UPDATE_SQL = "ALTER EXTENSION timescaledb UPDATE"


class ExtensionError(Exception):
    """The extension could not be updated (it is left at its old version)."""


def parse_version(value: str) -> tuple[int, ...] | None:
    """``"2.22.1"`` -> ``(2, 22, 1)``; None for anything else (``"2.23.0-dev"``)."""
    if not re.fullmatch(r"\d{1,4}(\.\d{1,4}){0,3}", value):
        return None
    return tuple(int(p) for p in value.split("."))


def is_older(installed: str, default: str) -> bool:
    """True when ``installed`` is a plain release strictly older than ``default``."""
    a, b = parse_version(installed), parse_version(default)
    return a is not None and b is not None and a < b


def connect_args(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """asyncpg connection arguments from the POSTGRES_* variables (as database_url_from_env)."""
    e = os.environ if env is None else env
    return {
        "host": e.get("POSTGRES_HOST", "db"),
        "port": int(e.get("POSTGRES_PORT", "5432")),
        "user": e.get("POSTGRES_USER", "suckerpot"),
        "password": e.get("POSTGRES_PASSWORD", ""),
        "database": e.get("POSTGRES_DB", "suckerpot"),
    }


async def read_versions(args: Mapping[str, Any]) -> tuple[str, str] | None:
    """(installed, default) of the timescaledb extension, None when it is not installed."""
    conn = await asyncpg.connect(**args)
    try:
        row = await conn.fetchrow(VERSIONS_SQL)
    finally:
        await conn.close()
    return None if row is None else (str(row[0]), str(row[1]))


async def _end_other_sessions(args: Mapping[str, Any]) -> None:
    conn = await asyncpg.connect(**args)
    try:
        await conn.fetchval(TERMINATE_SQL)
    finally:
        await conn.close()


async def _update_in_fresh_session(args: Mapping[str, Any], lock_timeout: str) -> None:
    # server_settings go in the startup packet: the ALTER is still the first statement.
    conn = await asyncpg.connect(**args, server_settings={"lock_timeout": lock_timeout})
    try:
        await conn.execute(UPDATE_SQL)
    finally:
        await conn.close()


async def update_timescaledb(
    env: Mapping[str, str] | None = None,
    *,
    attempts: int = 3,
    lock_timeout: str = "30s",
    pause: float = 2.0,
) -> tuple[str, str] | None:
    """Update the extension when it is older than the image's default version.

    Returns (old, new) when it was updated, None when nothing had to be done. Raises
    ExtensionError when the update failed (the extension is then unchanged).
    """
    args = connect_args(env)
    versions = await read_versions(args)
    if versions is None:
        return None
    installed, default = versions
    if not is_older(installed, default):
        return None
    last = ""
    for attempt in range(1, attempts + 1):
        try:
            await _end_other_sessions(args)
            await _update_in_fresh_session(args, lock_timeout)
            break
        except asyncpg.exceptions.LockNotAvailableError:
            last = "another session holds a lock on the extension catalog"
        except asyncpg.PostgresError as exc:
            # Not a lock problem: retrying would fail the same way.
            raise ExtensionError(_failed(installed, default, _pg_message(exc))) from exc
        if attempt < attempts:
            await asyncio.sleep(pause)
    else:
        raise ExtensionError(_failed(installed, default, last))
    after = await read_versions(args)
    if after is None or after[0] != default:
        found = "none" if after is None else after[0]
        raise ExtensionError(_failed(installed, default, f"the version is {found} afterwards"))
    return installed, default


def _pg_message(exc: Exception) -> str:
    # The server's message only (no connection details), on one line.
    msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
    return " ".join(str(msg).split())[:300]


def _failed(installed: str, default: str, why: str) -> str:
    return (
        f"updating the TimescaleDB extension from {installed} to {default} failed: {why}. "
        "Nothing was changed (the update is one transaction): the database still runs "
        f"TimescaleDB {installed}"
    )
