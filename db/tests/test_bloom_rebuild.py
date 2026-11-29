"""The legacy bloom index rebuild scheduled by migrate (suckerpot_db.bloom_rebuild), no database."""

from __future__ import annotations

from typing import Any

import pytest

from suckerpot_db import bloom_rebuild, entrypoint
from suckerpot_db.bloom_rebuild import PROC, apply_bloom_rebuild, legacy_chunks


class Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar(self) -> Any:
        return self.value


class FakeConn:
    """Answers the three reads of legacy_chunks(); records every statement."""

    def __init__(self, version: str | None, shape: int = 2, chunks: int = 0) -> None:
        self.version, self.shape, self.chunks = version, shape, chunks
        self.statements: list[str] = []

    def execute(self, stmt: Any, params: Any = None) -> Result:
        sql = str(stmt)
        self.statements.append(sql)
        if "extversion" in sql:
            return Result(self.version)
        if "compress_relid')" in sql:
            return Result(self.shape)
        if sql.startswith("SELECT count(*) FROM ("):
            return Result(self.chunks)
        return Result(None)


def test_nothing_before_the_portable_hash() -> None:
    # Up to 2.23 the legacy filters are still read: nothing to rebuild.
    assert legacy_chunks(FakeConn("2.23.1", chunks=5)) is None  # type: ignore[arg-type]
    assert legacy_chunks(FakeConn(None)) is None  # type: ignore[arg-type]
    assert legacy_chunks(FakeConn("2.31.0-dev", chunks=5)) is None  # type: ignore[arg-type]


def test_nothing_when_the_catalog_has_another_shape() -> None:
    assert legacy_chunks(FakeConn("2.31.0", shape=1, chunks=5)) is None  # type: ignore[arg-type]


def test_schedules_the_job_while_chunks_are_left() -> None:
    conn = FakeConn("2.31.0", chunks=12)
    assert apply_bloom_rebuild(conn) == 12  # type: ignore[arg-type]
    joined = "\n".join(conn.statements)
    assert "delete_job" in joined  # idempotent: the previous job goes first
    assert f"CREATE OR REPLACE PROCEDURE {PROC}" in joined
    assert f"add_job('{PROC}'" in joined
    # Never the read-time setting that can miss rows.
    assert "read_legacy_bloom1_v1" not in joined
    assert "recompress => true" in joined
    assert "disk_guard" in joined


def test_removes_the_job_when_done() -> None:
    conn = FakeConn("2.31.0", chunks=0)
    assert apply_bloom_rebuild(conn) == 0  # type: ignore[arg-type]
    joined = "\n".join(conn.statements)
    assert "delete_job" in joined
    assert f"DROP PROCEDURE IF EXISTS {PROC}" in joined
    assert "add_job" not in joined


def test_migrate_reports_and_never_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def left() -> int:
        return 7

    monkeypatch.setattr(entrypoint, "_apply_bloom_rebuild", left)
    entrypoint.schedule_bloom_rebuild()
    err = capsys.readouterr().err
    assert "7 compressed event chunks" in err
    assert bloom_rebuild.INTERVAL in err

    async def broken() -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(entrypoint, "_apply_bloom_rebuild", broken)
    entrypoint.schedule_bloom_rebuild()  # no SystemExit: the data is correct either way
    assert "scheduling the bloom index rebuild failed (RuntimeError)" in capsys.readouterr().err
