"""The per-source-address daily lookup share of the intel and contact workers.

An indicator seen from one address only may cost at most N lookups a day for that address, so
one sender spraying unique values cannot spend the day's provider quota. "Spent today" counts
the distinct indicators linked to the address that got an answer since midnight UTC.

Counting it per candidate row (a lookup over every link of the address, for every one of its
indicators) is quadratic in the links of a busy address: on a node with a few busy senders the
candidate query ran into the ingest role's statement timeout every cycle. So the addresses
that reached their share are read once per cycle, driven by today's answers (bounded by the
daily quotas), and the candidate query only excludes them; the exact count is then read for the
few rows a cycle returns (``spent_sql``).
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Table of answers -> extra condition on its rows (``x``) that counts as a spent lookup.
CHECKS = {
    "indicator_intel": "AND NOT ('not-checked' = ANY (x.tags))",
    "indicator_contact_checks": "",
}


def _today(table: str) -> str:
    return f"""
        SELECT DISTINCT x.indicator_id FROM {table} x
        WHERE x.checked_at > date_trunc('day', now()) {CHECKS[table]}
    """  # noqa: S608 - fixed table names and fragments only


async def capped_sources(session: AsyncSession, table: str, share: int) -> list[str]:
    """Source addresses that already spent ``share`` lookups today (as text, for an inet[])."""
    rows = await session.execute(
        text(
            f"""
            SELECT host(s.src_ip) AS ip
            FROM ({_today(table)}) x
            CROSS JOIN LATERAL (SELECT DISTINCT s.src_ip FROM indicator_sessions s
                                WHERE s.indicator_id = x.indicator_id) s
            GROUP BY s.src_ip HAVING count(*) >= :share
            """  # noqa: S608 - fixed table names and fragments only
        ),
        {"share": share},
    )
    return [r.ip for r in rows]


def spent_sql(table: str, ip_sql: str) -> str:
    """Scalar SQL: lookups spent today by the address in ``ip_sql`` (a column reference)."""
    return f"""(SELECT count(DISTINCT x.indicator_id) FROM indicator_sessions s2
               JOIN {table} x ON x.indicator_id = s2.indicator_id
               WHERE s2.src_ip = {ip_sql} AND x.checked_at > date_trunc('day', now())
                 {CHECKS[table]})"""  # noqa: S608 - fixed table names and fragments only
