"""The TimescaleDB extension update run by migrate (suckerpot_db.extension), without a database."""

from __future__ import annotations

from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest

from suckerpot_db import entrypoint, extension
from suckerpot_db.extension import ExtensionError, is_older, parse_version, update_timescaledb


def test_parse_version() -> None:
    assert parse_version("2.22.1") == (2, 22, 1)
    assert parse_version("2.31.0") == (2, 31, 0)
    assert parse_version("2.23.0-dev") is None
    assert parse_version("") is None


def test_is_older_compares_numbers_not_strings() -> None:
    assert is_older("2.9.3", "2.31.0")
    assert is_older("2.22.1", "2.31.0")
    assert not is_older("2.31.0", "2.31.0")
    assert not is_older("2.31.1", "2.31.0")
    # Unknown shapes are never "older": migrate does nothing rather than guess.
    assert not is_older("2.23.0-dev", "2.31.0")


class FakeConn:
    def __init__(self, db: FakeDb, settings: dict[str, str] | None) -> None:
        self.db = db
        self.settings = settings
        self.statements: list[str] = []
        db.sessions.append(self)

    async def fetchrow(self, sql: str) -> tuple[str, str] | None:
        self.statements.append(sql)
        return None if self.db.installed is None else (self.db.installed, self.db.default)

    async def fetchval(self, sql: str) -> int:
        self.statements.append(sql)
        return 2

    async def execute(self, sql: str) -> str:
        self.statements.append(sql)
        if self.db.failures:
            raise self.db.failures.pop(0)
        self.db.installed = self.db.default
        return "ALTER EXTENSION"

    async def close(self) -> None:
        pass


class FakeDb:
    def __init__(self, installed: str | None, default: str = "2.31.0") -> None:
        self.installed = installed
        self.default = default
        self.sessions: list[FakeConn] = []
        self.failures: list[Exception] = []

    async def connect(self, **kwargs: Any) -> FakeConn:
        return FakeConn(self, kwargs.get("server_settings"))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Any:
    def make(installed: str | None, default: str = "2.31.0") -> FakeDb:
        db = FakeDb(installed, default)
        monkeypatch.setattr("suckerpot_db.extension.asyncpg.connect", db.connect)
        return db

    return make


ENV = {"POSTGRES_HOST": "db", "POSTGRES_PASSWORD": "x"}


async def test_nothing_to_do_when_current(fake: Any) -> None:
    db = fake("2.31.0")
    assert await update_timescaledb(ENV) is None
    assert len(db.sessions) == 1
    assert extension.UPDATE_SQL not in db.sessions[0].statements


async def test_nothing_to_do_without_the_extension(fake: Any) -> None:
    db = fake(None)
    assert await update_timescaledb(ENV) is None
    assert len(db.sessions) == 1


async def test_update_is_the_first_statement_of_a_fresh_session(fake: Any) -> None:
    db = fake("2.22.1")
    assert await update_timescaledb(ENV) == ("2.22.1", "2.31.0")
    check, terminate, alter, after = db.sessions
    assert check.statements == [extension.VERSIONS_SQL]
    assert terminate.statements == [extension.TERMINATE_SQL]
    # The only statement of its session; the lock timeout comes with the connection.
    assert alter.statements == [extension.UPDATE_SQL]
    assert alter.settings == {"lock_timeout": "30s"}
    assert after.statements == [extension.VERSIONS_SQL]


async def test_lock_timeouts_are_retried(fake: Any) -> None:
    db = fake("2.22.1")
    db.failures = [asyncpg.exceptions.LockNotAvailableError("lock timeout")]
    assert await update_timescaledb(ENV, pause=0) == ("2.22.1", "2.31.0")
    alters = [s for s in db.sessions if s.statements == [extension.UPDATE_SQL]]
    assert len(alters) == 2


async def test_gives_up_after_the_attempts(fake: Any) -> None:
    db = fake("2.22.1")
    db.failures = [asyncpg.exceptions.LockNotAvailableError("x") for _ in range(3)]
    pattern = r"from 2\.22\.1 to 2\.31\.0 failed.*Nothing was changed"
    with pytest.raises(ExtensionError, match=pattern):
        await update_timescaledb(ENV, pause=0)
    assert db.installed == "2.22.1"


async def test_other_errors_fail_at_once(fake: Any) -> None:
    db = fake("2.22.1")
    db.failures = [asyncpg.exceptions.InsufficientPrivilegeError("must be owner")]
    with pytest.raises(ExtensionError, match="must be owner"):
        await update_timescaledb(ENV, pause=0)
    assert len([s for s in db.sessions if s.statements == [extension.UPDATE_SQL]]) == 1


def test_migrate_stops_before_alembic_when_the_update_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def boom() -> None:
        raise ExtensionError("updating the TimescaleDB extension from 2.22.1 to 2.31.0 failed: x")

    ran: list[list[str]] = []
    monkeypatch.setattr(entrypoint, "update_timescaledb", boom)
    monkeypatch.setattr("suckerpot_db.entrypoint.subprocess.run", lambda a, **k: ran.append(a))
    monkeypatch.setenv("SUCKERPOT_ALLOW_DEFAULT_SECRETS", "1")
    for name in entrypoint.SECRET_VARS:
        monkeypatch.setenv(name, "x")
    with pytest.raises(SystemExit) as exc:
        entrypoint.main([])
    assert exc.value.code == 1
    assert ran == []
    assert "from 2.22.1 to 2.31.0 failed" in capsys.readouterr().err


def test_migrate_logs_the_update(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def done() -> tuple[str, str]:
        return ("2.22.1", "2.31.0")

    monkeypatch.setattr(entrypoint, "update_timescaledb", done)
    entrypoint.update_extension()
    assert "TimescaleDB extension updated from 2.22.1 to 2.31.0" in capsys.readouterr().err


def test_only_alembic_upgrade_updates_the_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(entrypoint, "update_extension", lambda: called.append(True))

    class Done:
        returncode = 3

    monkeypatch.setattr("suckerpot_db.entrypoint.subprocess.run", lambda a, **k: Done())
    monkeypatch.setenv("SUCKERPOT_ALLOW_DEFAULT_SECRETS", "1")
    for name in entrypoint.SECRET_VARS:
        monkeypatch.setenv(name, "x")
    with pytest.raises(SystemExit):
        entrypoint.main(["alembic", "current"])
    assert called == []
