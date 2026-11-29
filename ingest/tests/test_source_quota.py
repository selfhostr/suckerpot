"""The per-source-address daily share read once per cycle (no database)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from ingest.enrichment.source_quota import capped_sources, spent_sql


class FakeSession:
    def __init__(self, ips: list[str]) -> None:
        self.ips = ips
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, stmt: Any, params: dict[str, Any]) -> list[SimpleNamespace]:
        self.calls.append((str(stmt), params))
        return [SimpleNamespace(ip=ip) for ip in self.ips]


async def test_capped_sources_reads_today_once_and_returns_addresses() -> None:
    session = FakeSession(["198.51.100.9", "2001:db8::1"])
    got = await capped_sources(session, "indicator_intel", 20)  # type: ignore[arg-type]
    assert got == ["198.51.100.9", "2001:db8::1"]
    (sql, params), *rest = session.calls
    assert not rest
    assert params == {"share": 20}
    assert "FROM indicator_intel x" in sql
    assert "date_trunc('day', now())" in sql
    assert "not-checked" in sql  # answers never sent anywhere spend nothing
    assert "HAVING count(*) >= :share" in sql


async def test_contact_checks_have_no_not_checked_marker() -> None:
    session = FakeSession([])
    assert await capped_sources(session, "indicator_contact_checks", 5) == []  # type: ignore[arg-type]
    assert "not-checked" not in session.calls[0][0]


def test_spent_sql_counts_one_address() -> None:
    sql = spent_sql("indicator_intel", "c.one")
    assert "s2.src_ip = c.one" in sql
    assert "count(DISTINCT x.indicator_id)" in sql


def test_only_known_tables() -> None:
    with pytest.raises(KeyError):
        spent_sql("events", "c.one")
