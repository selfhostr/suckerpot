"""One-shot migrate entrypoint: check passwords, run Alembic, then apply the database roles.

M40: on a standby hub the database is a streaming replica. It cannot be changed, and it already
has the primary's schema, roles and grants, so migrate checks that and stops with success.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from .roles import RoleError, apply_roles, check_passwords


async def _apply() -> None:
    engine = create_async_engine(os.environ["HUB_MIGRATE_DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(apply_roles)
    finally:
        await engine.dispose()


async def _in_recovery() -> bool:
    engine = create_async_engine(os.environ["HUB_MIGRATE_DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            return bool((await conn.execute(text("SELECT pg_is_in_recovery()"))).scalar())
    finally:
        await engine.dispose()


def main() -> None:
    problems = check_passwords(os.environ)
    if problems:
        print("hub-migrate: refusing to run:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        sys.exit(1)
    try:
        replica = asyncio.run(_in_recovery())
    except Exception as exc:
        print(f"hub-migrate: database not reachable ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)
    if replica:
        print(
            "hub-migrate: the database is a standby replica; schema and roles come from the "
            "primary, nothing to do",
            file=sys.stderr,
        )
        return
    rc = subprocess.run(["alembic", "upgrade", "head"], check=False).returncode  # noqa: S607
    if rc != 0:
        sys.exit(rc)
    try:
        asyncio.run(_apply())
    except RoleError as exc:
        print(f"hub-migrate: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(
            f"hub-migrate: applying database roles failed ({type(exc).__name__})", file=sys.stderr
        )
        sys.exit(1)
    print("hub-migrate: schema and roles are up to date", file=sys.stderr)


if __name__ == "__main__":
    main()
