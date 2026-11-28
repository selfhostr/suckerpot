"""How many form reports wait to be submitted (M38, docs/dev/design/m38.md section 6).

The same rule as the queue of ``GET /api/v1/abuse/forms``: a form report that is still a draft or
reviewed, not demo data, to a recipient that is not muted, with at least one source. Providers
are counted as the queue groups its cards: the caller gives the provider of each report
(``suckerpot_reporting.forms.Directory.provider_of``, the shared directory entry, else the desk),
so one provider with several abuse mailboxes counts once. The API's Today page and the ingest
weekly report both count with this, so the numbers agree with the cards.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# The ASNs of a report's subjects, as the queue reads them from its evidence to match the
# shared directory (``api.abuse._asns_of``).
FORM_QUEUE_ROWS_SQL = """
SELECT r.id, r.recipient_id, c.form_entry, COALESCE(c.override_mailbox, c.mailbox) AS mailbox,
       ARRAY(
           SELECT DISTINCT (s ->> 'asn')::bigint
           FROM jsonb_array_elements(
               CASE WHEN jsonb_typeof(r.evidence -> 'subjects') = 'array'
                    THEN r.evidence -> 'subjects' ELSE '[]'::jsonb END) s
           WHERE jsonb_typeof(s -> 'asn') = 'number' AND (s ->> 'asn') ~ '^[0-9]{1,10}$'
       ) AS asns
FROM abuse_reports r
JOIN abuse_recipients c ON c.id = r.recipient_id
WHERE r.channel = 'form' AND r.status IN ('draft', 'reviewed') AND NOT r.demo AND NOT c.muted
  AND EXISTS (SELECT 1 FROM abuse_report_subjects s WHERE s.report_id = r.id)
ORDER BY r.week, r.id
"""


@dataclass(frozen=True, slots=True)
class FormQueueRow:
    """One open form report of the queue, with what its provider is decided by."""

    id: int
    recipient_id: int
    form_entry: str | None
    mailbox: str | None
    asns: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class FormQueueCount:
    """Form reports still to submit, and the number of providers they go to."""

    reports: int
    providers: int


async def form_queue_rows(session: AsyncSession) -> list[FormQueueRow]:
    rows = (await session.execute(text(FORM_QUEUE_ROWS_SQL))).all()
    return [
        FormQueueRow(
            id=int(r.id),
            recipient_id=int(r.recipient_id),
            form_entry=r.form_entry,
            mailbox=r.mailbox,
            asns=tuple(int(a) for a in (r.asns or ())),
        )
        for r in rows
    ]


def count_rows(
    rows: list[FormQueueRow], provider_of: Callable[[FormQueueRow], str]
) -> FormQueueCount:
    return FormQueueCount(reports=len(rows), providers=len({provider_of(r) for r in rows}))


async def form_queue_count(
    session: AsyncSession, provider_of: Callable[[FormQueueRow], str]
) -> FormQueueCount:
    """The open form reports and their providers, ``provider_of`` giving each report's."""
    return count_rows(await form_queue_rows(session), provider_of)


def form_queue_sentence(count: FormQueueCount) -> str:
    """``"3 reports to submit by web form, for 2 providers"``, or "" when the queue is empty."""
    if count.reports <= 0:
        return ""
    reports = f"{count.reports:,} report{'' if count.reports == 1 else 's'}"
    providers = f"{count.providers:,} provider{'' if count.providers == 1 else 's'}"
    return f"{reports} to submit by web form, for {providers}"


__all__ = [
    "FORM_QUEUE_ROWS_SQL",
    "FormQueueCount",
    "FormQueueRow",
    "count_rows",
    "form_queue_count",
    "form_queue_rows",
    "form_queue_sentence",
]
