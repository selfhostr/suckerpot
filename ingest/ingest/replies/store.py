"""Relevance from headers, then matching, classifying and storing one reply (design M26, 4.3).

Mail unrelated to a report is never stored and never flagged (O4): the body is fetched only
after the headers show a link to a report or a delivery status notification, and a mail that
matches nothing is stored only if it is such a notification or comes from a known recipient.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .desk import learn
from .match import (
    Match,
    RecentReport,
    Trust,
    by_message_id,
    by_token,
    find_match,
    find_tokens,
    from_known_recipient,
    is_verified,
    report_trust,
)
from .parse import HeaderView, ParsedReply, strip_quoted
from .rules import ReplyRules

DELAYED_RULE = "delayed-dsn"
INSERT_REPLY = """
INSERT INTO abuse_replies (source, uidvalidity, uid, message_id_sha256, received_at, date_header,
    from_address, from_domain, subject, auth, report_id, match_method, verified, classification,
    classification_source, rule_id, ticket_id, dsn_status, size_bytes, truncated, attachments,
    excerpt, reviewed_at, reviewed_by)
VALUES (:source, :uidvalidity, :uid, :mid, :received, :sent, :from_address, :from_domain,
    :subject, :auth, :report_id, :method, :verified, :classification, 'rule', :rule_id, :ticket,
    :dsn_status, :size, :truncated, CAST(:attachments AS jsonb), :excerpt, :reviewed_at,
    :reviewed_by)
ON CONFLICT DO NOTHING
RETURNING id
"""


# An address or host name as a desk writes it in its own text (M38, per-source outcomes).
NAME: Final = re.compile(r"[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]+|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
MAX_NAMES: Final = 100


def named_values(text_: str) -> set[str]:
    """The first ``MAX_NAMES`` addresses and host names of a text, lower-case, trailing dots off."""
    out: list[str] = []
    for m in NAME.finditer(text_):
        value = m.group(0).strip(".:").lower()
        if value and value not in out:
            out.append(value)
        if len(out) >= MAX_NAMES:
            break
    return set(out)


INSERT_SOURCE = """
INSERT INTO abuse_subject_outcomes (report_id, kind, subject_type, value, reply_id, ticket_id)
VALUES (:r, :k, :t, :v, :reply, :ticket)
ON CONFLICT DO NOTHING
"""


async def link_sources(
    session: AsyncSession,
    *,
    reply_id: int,
    report_id: int,
    found: Match,
    reply: ParsedReply,
    ticket: str | None,
) -> int:
    """Which sources of the report this verified reply speaks about: every source whose XARF id
    it quotes and every source it names, both in its own text (never the quoted original). A
    ticket number goes to a source only when the reply names exactly that one."""
    rows = (
        await session.execute(
            text(
                "SELECT kind, subject_type, value FROM abuse_report_subjects WHERE report_id = :r"
            ),
            {"r": report_id},
        )
    ).all()
    names = named_values(strip_quoted(reply.body))
    named = {(r.kind, r.subject_type, r.value) for r in rows if r.value.lower() in names}
    linked = set(named)
    if found.report_id == report_id:
        linked.update(found.subjects)
    one = next(iter(named)) if len(named) == 1 else None
    for kind, stype, value in sorted(linked):
        await session.execute(
            text(INSERT_SOURCE),
            {
                "r": report_id,
                "k": kind,
                "t": stype,
                "v": value,
                "reply": reply_id,
                "ticket": ticket if (kind, stype, value) == one else None,
            },
        )
    return len(linked)


KIT_REPORTS = """
SELECT k.id FROM abuse_reports r
JOIN abuse_reports k ON k.id = r.id OR k.form_kit = r.form_kit
WHERE r.id = :r ORDER BY k.id
"""


async def kit_reports(session: AsyncSession, report_id: int) -> list[int]:
    """The report and every report submitted with it in one form kit (M38 section 6.11): a
    form desk quotes the kit's reference, the token of its first report only."""
    rows = (await session.execute(text(KIT_REPORTS), {"r": report_id})).scalars().all()
    return [int(r) for r in rows] or [report_id]


@dataclass(frozen=True, slots=True)
class Stored:
    status: str  # stored | duplicate | dropped | not_sent
    reply_id: int | None = None
    report_id: int | None = None
    matched: bool = False


async def is_relevant(session: AsyncSession, view: HeaderView, recent: list[RecentReport]) -> bool:
    """From the headers alone: does this mail link to a report, look like a delivery status
    notification, or come from a recipient we wrote to?"""
    if view.looks_like_dsn or _known(view, recent):
        return True
    if await by_message_id(session, view.reference_ids) is not None:
        return True
    rid, seen = await by_token(session, find_tokens(view.subject))
    # An XARF report id alone in a subject is not enough: anyone can write a UUID. A desk that
    # quotes one is a party we wrote to, which ``_known`` already lets in.
    return rid is not None or seen


def _known(view: HeaderView, recent: list[RecentReport]) -> bool:
    return from_known_recipient(
        ParsedReply(from_address=view.from_address, from_domain=view.from_domain),
        recent,  # only the sender is read
    )


def _is_dsn(reply: ParsedReply) -> bool:
    return (
        reply.content_type == "multipart/report"
        or reply.from_local in ("mailer-daemon", "postmaster")
        or reply.dsn_action is not None
    )


async def store_reply(
    session: AsyncSession,
    rules: ReplyRules,
    reply: ParsedReply,
    *,
    source: str,
    received_at: datetime,
    recent: list[RecentReport],
    uidvalidity: int | None = None,
    uid: int | None = None,
    hint_report_id: int | None = None,
    owner: str | None = None,
) -> Stored:
    """Match, classify and insert, inside the caller's transaction.

    ``source='paste'`` is the owner's own act: the reply is stored even when nothing matches,
    a report hint from the owner links it, and a linked reply counts as confirmed by them."""
    ticket = rules.extract_ticket(reply)
    found = await find_match(session, reply, ticket=ticket, recent=recent)
    if found.report_id is None and hint_report_id is not None:
        found = Match(hint_report_id, "manual")
    if found.report_id is None and source == "imap":
        if not (_is_dsn(reply) or from_known_recipient(reply, recent)):
            return Stored("dropped")
    if found.report_id is not None and found.method == "manual":
        state = (
            await session.execute(
                text("SELECT status FROM abuse_reports WHERE id = :i"), {"i": found.report_id}
            )
        ).first()
        if state is None or state.status not in ("sent", "closed"):
            return Stored("not_sent")
    verdict = rules.classify(reply, matched=found.report_id is not None)
    if verdict.rule_id == DELAYED_RULE and source == "imap":
        return Stored("dropped")  # still being retried: no answer, no bounce, nothing to keep
    trust = await report_trust(session, found.report_id) if found.report_id is not None else Trust()
    by_owner = source == "paste" and found.report_id is not None
    verified = by_owner or is_verified(found, reply, trust, verdict.outcome)
    row = (
        await session.execute(
            text(INSERT_REPLY),
            {
                "source": source,
                "uidvalidity": uidvalidity,
                "uid": uid,
                "mid": reply.message_id_sha256,
                "received": received_at,
                "sent": reply.sent_at,
                "from_address": reply.from_address,
                "from_domain": reply.from_domain,
                "subject": reply.subject or None,
                "auth": reply.auth,
                "report_id": found.report_id,
                "method": found.method,
                "verified": verified,
                "classification": verdict.outcome,
                "rule_id": verdict.rule_id,
                "ticket": verdict.ticket_id,
                "dsn_status": reply.dsn_status,
                "size": reply.size_bytes,
                "truncated": reply.truncated,
                "attachments": json.dumps(reply.attachments),
                "excerpt": reply.excerpt or None,
                "reviewed_at": received_at if by_owner else None,
                "reviewed_by": (owner or "")[:120] or None if by_owner else None,
            },
        )
    ).first()
    if row is None:
        return Stored("duplicate")
    await learn(
        session,
        reply,
        report_id=found.report_id,
        verified=verified,
        outcome=verdict.outcome,
        rule_id=verdict.rule_id,
    )
    # Per-source outcomes (M38): verified replies only; a bounce is about the whole mail. A
    # reply to a form kit speaks for the sources of every report submitted in it.
    if verified and found.report_id is not None and verdict.outcome != "bounce":
        for report_id in await kit_reports(session, found.report_id):
            await link_sources(
                session,
                reply_id=int(row.id),
                report_id=report_id,
                found=found,
                reply=reply,
                ticket=verdict.ticket_id,
            )
    return Stored("stored", int(row.id), found.report_id, found.report_id is not None)
