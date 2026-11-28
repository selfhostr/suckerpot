"""Host-script entry point: ``python -m ingest.network.cli status --json | leave | join | update``.

Used by ``status.sh`` and ``participant.sh`` through ``docker compose exec -T ingest``. Output is
one JSON document on stdout. It holds no key, no secret and no attacker data; only
``status --last-batch`` adds the exact body of the last submission, which holds attacker
addresses (design M32 section 10).

``status --json`` shape (``schema`` 1)::

    {"schema": 1, "generated_at": "<UTC>", "mode": "participant|full", "enabled": bool,
     "level": "ok|warning|error", "warnings": [code], "errors": [code],
     "state": "off|not_joined|left|enrolling|member|leaving|error", "pseudonym", "node",
     "standing", "counts_from", "path", "self_address", "hub": {"host", "last_contact",
     "signature_ok"}, "last_error": {"code", "since": "<UTC>"|null}|null,
     "error_code": str|null, "joined_at": "<UTC>"|null,
     "sent": [{"day", "sources", "links", "files"}], "reveals_7d": int,
     "sessions_24h": {"<sensor>": int},    # flat keys, the host renderer reads these
     "network": {
       "hub_configured": bool, "hub_host": str|null, "hub_key_differs_from_release": bool,
       "path": "direct|vpn",
       "consent": {"state": "valid|missing|consent_outdated|consent_invalid",
                   "day": "<date>"|null, "items": [str]},
       "membership": {"desired", "state", "pseudonym", "fingerprint", "standing",
                      "enrolled_day", "eligible_from_day", "counts_toward_consensus": bool,
                      "left_day", "requested_by", "last_error",
                      "auto_retry": bool,    # a refused join the worker tries again by itself
                      "country": str|null, "show_country": bool,
                      "profile_synced": bool},   # the hub has the name and country shown here
       "hub_contact": {"last_at": "<UTC>"|null, "age_hours": float|null},
       "hub_in_use": {"slot": "primary|standby"|null, "host": str|null, "index": int|null,
                      "hubs": int, "epoch": int, "max_epoch": int, "switches": int,
                      "switched_at": "<UTC>"|null, "fence_unknown": bool,
                      "reported": [{"host", "state": "active|standby|limited|none",
                                    "epoch": int}|null]}|null,   # M40: null until the worker ran
       "own_address": {"state": "manual|learned|waiting", "waiting_days": int|null},
       "sent": [{"day", "status", "sources", "links", "c2", "files"}],   # newest first, <= 7
       "verify_reveals": {"enabled": bool, "last_7_days": int},
       "verifier": {"enabled": bool, "state": str, "tasks": {"<task state>": int}}},
     "last_batch": {"day": "<date>", "batch": {...}}|null,   # only with --last-batch
     "report_effect": {"verdict", "horizon", "pairs", "needed", "discordant",
                       "needed_discordant", "seen_reported", "seen_control", "lo", "hi",
                       "line"}|null}   # M38: null until an attack-source report was sent

Flat keys for status.sh repeat ``country``, ``show_country``, ``profile_synced`` and
``hub_in_use``.

``hub-epochs show`` prints the hub epoch fence (M40) per hub key; ``hub-epochs reset [--key K]``
forgets it (after a hub was rebuilt on purpose with a lower epoch), then ingest must restart.

``update [--pseudonym NAME | --no-pseudonym] [--country CC | --no-country]
[--show-country | --hide-country]`` changes the node name and the country of a node that is a
member or joining (the same rules as ``PATCH /network/membership`` of the API, for participant
installs, which have no API). The worker sends the change to the hub at its next cycle; the hub
refuses a taken name, and the worker then puts the old values back with ``pseudonym_taken``.

Warning codes: ``submit_paused_self_address`` (a due day is held back because the own address is
unknown or expired), ``waiting_self_address`` (more than 2 days), ``hub_contact_old`` (over 26 h),
``consent_outdated``, ``hub_key_differs_from_release``. Error codes: ``hub_signature``,
``guard_failed``. The caller turns ``level`` into exit code 0, 1 or 2.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from suckerpot_db import create_engine, create_session_factory
from suckerpot_db.network_names import clean_pseudonym, pseudonym_problem, valid_country
from suckerpot_db.report_effect import Cells, cells_sql, status_json, status_line, summarize
from suckerpot_db.session_counts import sql_sessions_count
from suckerpot_netproto import defaults

from ingest.abuse.selfterms import auto_confirm_enabled, parse_self_address

from . import participant
from .config import NetworkSettings
from .store import SqlHubEpochs, SqlStore
from .verifier import SqlVerifyStore

SCHEMA = 1
SENT_DAYS = 7
CONTACT_WARN_H = 26
WAITING_WARN_DAYS = 2
OWN_ADDRESS_FRESH_H = 72
ERROR_CODES = frozenset({"hub_signature", "guard_failed"})
REPORTED_STATES = frozenset({"active", "standby", "limited", "none"})
HUB_KEY_TEXT = re.compile(r"[A-Za-z0-9_-]{43}")

log = logging.getLogger("ingest.network.cli")


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _day(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def settings_of(env: Mapping[str, str]) -> NetworkSettings | None:
    try:
        return NetworkSettings.from_env(env)
    except ValueError:
        return None


def key_differs_from_release(settings: NetworkSettings) -> bool:
    """True when the pinned hub keys do not contain every key of the release defaults."""
    try:
        release = defaults.load().hub_keys
    except defaults.DefaultsError:
        return False
    return bool(release) and not set(release) <= set(settings.hub_keys)


async def _own_address(session: AsyncSession, env: Mapping[str, str]) -> str:
    if parse_self_address(env.get("SELF_ADDRESS", "")) is not None:
        return "manual"
    auto = auto_confirm_enabled(env)
    row = (
        await session.execute(
            text(
                """
                SELECT
                  count(*) FILTER (WHERE source = 'manual') AS manual,
                  count(*) FILTER (WHERE source = 'learned'
                        AND (confirmed OR (CAST(:auto AS boolean) AND kind = 'address'))
                        AND last_seen > now() - make_interval(hours => :h)) AS learned
                FROM report_self_terms WHERE kind IN ('address', 'cidr')
                """
            ),
            {"h": OWN_ADDRESS_FRESH_H, "auto": auto},
        )
    ).one()
    return "manual" if row.manual else "learned" if row.learned else "waiting"


EFFECT_DAYS = 90


async def report_effect(session: AsyncSession, moment: datetime) -> dict[str, Any] | None:
    """The report effect at 7 days over the last 90 days (M38 G1), or None when the measure
    does not exist yet or no report naming an address was ever sent. Information, never a
    warning."""
    have = await session.scalar(
        text(
            "SELECT to_regclass('public.report_effect_summary') IS NOT NULL AND EXISTS ("
            "SELECT 1 FROM abuse_reports r JOIN abuse_report_subjects s ON s.report_id = r.id "
            "WHERE r.sent_at IS NOT NULL AND NOT r.demo AND s.subject_type = 'ip')"
        )
    )
    if not have:
        return None
    r = (
        await session.execute(
            text(cells_sql(7)),
            {"since": moment - timedelta(days=EFFECT_DAYS), "until": moment},
        )
    ).one()
    effect = summarize(Cells(int(r.a), int(r.b), int(r.c), int(r.d)), 7)
    return {**status_json(effect), "line": status_line(effect)}


def hub_in_use(detail: Mapping[str, Any], settings: NetworkSettings) -> dict[str, Any] | None:
    """Which hub the worker uses (M40), from its status row. None when the worker has not
    published it yet (an older ingest, the network off, no hub). Values are checked, not trusted
    blindly: the row is written by ingest, but this output is printed on the host."""
    raw = detail.get("hub_router")
    if not settings.hub_configured or not isinstance(raw, Mapping):
        return None

    def num(key: str) -> int:
        value = raw.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    hosts = [h.lower() for h in (urlsplit(u).hostname or "" for u in settings.hub_urls)]
    raw_index = raw.get("index")
    index: int | None = None
    if isinstance(raw_index, int) and not isinstance(raw_index, bool):
        index = raw_index if 1 <= raw_index <= len(hosts) else None
    switched = _parse_iso(raw.get("switched_at"))
    reported: list[dict[str, Any] | None] = []
    seen = raw.get("reported")
    for i, host in enumerate(hosts):
        item = seen[i] if isinstance(seen, list) and i < len(seen) else None
        state = item.get("state") if isinstance(item, Mapping) else None
        if state not in REPORTED_STATES:
            reported.append(None)  # not probed since ingest started
            continue
        epoch = item.get("epoch") if isinstance(item, Mapping) else 0
        ok = isinstance(epoch, int) and not isinstance(epoch, bool) and epoch >= 0
        reported.append({"host": host, "state": state, "epoch": epoch if ok else 0})
    return {
        "slot": None if index is None else ("primary" if index == 1 else "standby"),
        "host": None if index is None else hosts[index - 1],
        "index": index,
        "hubs": len(hosts),
        "epoch": num("epoch"),
        "max_epoch": num("max_epoch"),
        "switches": num("switches"),
        "switched_at": _iso(switched),
        "fence_unknown": raw.get("fence_unknown") is True,
        "reported": reported,
    }


async def build_status(
    factory: async_sessionmaker[AsyncSession],
    env: Mapping[str, str],
    *,
    now: datetime | None = None,
    last_batch: bool = False,
) -> dict[str, Any]:
    moment = now or datetime.now(UTC)
    settings = settings_of(env) or NetworkSettings()
    consent_state, consent = participant.parse(settings.consent)
    m = await SqlStore(factory).membership()
    async with factory() as session:
        subs = (
            await session.execute(
                text(
                    "SELECT day, status, counts, sent_at FROM network_submissions "
                    "ORDER BY day DESC LIMIT :n"
                ),
                {"n": SENT_DAYS},
            )
        ).all()
        detail_row = (
            await session.execute(text("SELECT detail FROM enrichment_status WHERE name='network'"))
        ).first()
        own = await _own_address(session, env)
        sensors = (
            await session.execute(
                text(
                    f"SELECT sensor, {sql_sessions_count()} AS n FROM sessions "  # noqa: S608
                    "WHERE started_at >= now() - interval '24 hours' GROUP BY sensor"
                )
            )
        ).all()
        batch_row = (
            (
                await session.execute(
                    text(
                        "SELECT day, payload FROM network_submissions "
                        "WHERE payload IS NOT NULL ORDER BY day DESC LIMIT 1"
                    )
                )
            ).first()
            if last_batch
            else None
        )
        try:
            effect = await report_effect(session, moment)
        except Exception:  # an old schema or a missing grant must not break the status
            effect = None
    tasks = await SqlVerifyStore(factory).counts()
    detail: dict[str, Any] = detail_row.detail if detail_row is not None else {}

    member = m.state == "member"
    stamps = [t for t in (m.last_pull_at, m.last_summary_at) if t is not None]
    stamps += [r.sent_at for r in subs if r.sent_at is not None]
    worker_contact = _parse_iso(detail.get("last_contact")) if member else None
    if worker_contact is not None:
        stamps.append(worker_contact)  # any 2xx signed answer, even when a later step failed
    last_contact = max(stamps) if stamps else None
    age_h = None if last_contact is None else (moment - last_contact).total_seconds() / 3600
    waiting_days: int | None = None
    if own == "waiting" and member and m.enrolled_day is not None:
        waiting_days = max(0, (moment.date() - m.enrolled_day).days)

    in_use = hub_in_use(detail, settings)
    differs = key_differs_from_release(settings) if settings.hub_configured else False
    warnings: list[str] = []
    errors: list[str] = []
    paused = member and own == "waiting" and m.last_error_code == "waiting_self_address"
    if paused:
        # Not only "not learned yet": the worker already held a due day back for it.
        warnings.append("submit_paused_self_address")
    elif waiting_days is not None and waiting_days > WAITING_WARN_DAYS:
        warnings.append("waiting_self_address")
    if member and (age_h is None or age_h > CONTACT_WARN_H):
        warnings.append("hub_contact_old")
    if settings.participant and consent_state == participant.OUTDATED:
        warnings.append("consent_outdated")
    if differs:
        warnings.append("hub_key_differs_from_release")
    if m.last_error_code in ERROR_CODES:
        errors.append(m.last_error_code)
    # Since when the stored error holds (the worker keeps it in its status row).
    error_since = (
        _parse_iso(detail.get("error_since"))
        if m.last_error_code is not None and detail.get("error_code") == m.last_error_code
        else None
    )
    # A refused join the worker tries again by itself (the same rule as the worker's).
    heals = participant.can_self_heal(
        state=m.state, desired=m.desired, left_day=m.left_day, requested_by=m.requested_by,
        error_code=m.last_error_code, consent=consent, today=moment.date(),
    )  # fmt: skip
    auto_retry = settings.enabled and settings.hub_configured and heals
    synced = member and (m.pseudonym, m.country, bool(m.show_country)) == (
        m.synced_pseudonym, m.synced_country, bool(m.synced_show_country),
    )  # fmt: skip
    joined_at = m.requested_at
    if joined_at is None and m.enrolled_day is not None:
        joined_at = datetime.combine(m.enrolled_day, datetime.min.time(), UTC)

    sent = []
    for r in subs:
        counts = r.counts or {}
        sent.append(
            {
                "day": _day(r.day),
                "status": r.status,
                "sources": int(counts.get("sources", 0)),
                "links": int(counts.get("payloads", 0)),
                "c2": int(counts.get("c2", 0)),
                "files": int(counts.get("files", 0)),
            }
        )
    week_ago = (moment - timedelta(days=SENT_DAYS)).date().isoformat()
    revealed = sum(int(n) for d, n in (detail.get("revealed") or {}).items() if str(d) > week_ago)
    out: dict[str, Any] = {
        "schema": SCHEMA,
        "generated_at": _iso(moment),
        "mode": settings.stack_mode,
        "enabled": settings.enabled,
        "level": "error" if errors else "warning" if warnings else "ok",
        "warnings": warnings,
        "errors": errors,
        "network": {
            "hub_configured": settings.hub_configured,
            "hub_host": settings.hub_host or None,
            "hub_key_differs_from_release": differs,
            "path": "direct" if settings.egress_mode == "direct" else "vpn",
            "consent": {
                "state": consent_state,
                "day": _day(consent.day) if consent else None,
                "items": sorted(consent.items) if consent else [],
            },
            "membership": {
                "desired": m.desired,
                "state": m.state,
                "pseudonym": m.pseudonym,
                "fingerprint": m.fingerprint,
                "standing": m.standing,
                "enrolled_day": _day(m.enrolled_day),
                "eligible_from_day": _day(m.eligible_from_day),
                "counts_toward_consensus": bool(
                    member
                    and m.eligible_from_day is not None
                    and m.eligible_from_day <= moment.date()
                ),
                "left_day": _day(m.left_day),
                "requested_by": m.requested_by,
                "last_error": m.last_error_code,
                "auto_retry": auto_retry,
                "country": m.country.strip() if m.country else None,
                "show_country": bool(m.show_country),
                "profile_synced": synced,
            },
            "hub_contact": {
                "last_at": _iso(last_contact),
                "age_hours": None if age_h is None else round(age_h, 1),
            },
            "hub_in_use": in_use,
            "own_address": {"state": own, "waiting_days": waiting_days},
            "sent": sent,
            "verify_reveals": {
                "enabled": bool(detail.get("verify_reveals", False)),
                "last_7_days": revealed,
            },
            "verifier": {
                "enabled": settings.verifier,
                "state": str(detail.get("verifier", "off")) if settings.verifier else "off",
                "tasks": tasks,
            },
        },
    }
    # Flat keys for the host renderer (status.sh). Every one is optional there.
    flat_state = m.state
    if m.state == "off":
        flat_state = "left" if m.left_day is not None else "not_joined"
    out.update(
        state=flat_state,
        pseudonym=m.pseudonym,
        node=m.fingerprint,
        standing=m.standing,
        counts_from=_day(m.eligible_from_day),
        path="direct" if settings.egress_mode == "direct" else "vpn",
        self_address=own,
        hub={
            "host": settings.hub_host or None,
            "last_contact": _iso(last_contact),
            "signature_ok": m.last_error_code != "hub_signature",
        },
        last_error=None
        if m.last_error_code is None
        else {"code": m.last_error_code, "since": _iso(error_since)},
        error_code=m.last_error_code,
        joined_at=_iso(joined_at),
        sent=[{k: r[k] for k in ("day", "sources", "links", "files")} for r in sent],
        reveals_7d=revealed,
        country=m.country.strip() if m.country else None,
        show_country=bool(m.show_country),
        profile_synced=synced,
        hub_in_use=in_use,
        sessions_24h={r.sensor: int(r.n) for r in sensors},
        report_effect=effect,
    )
    if last_batch:
        out["last_batch"] = (
            None if batch_row is None else {"day": _day(batch_row.day), "batch": batch_row.payload}
        )
    return out


async def leave(factory: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    """Ask the worker to leave. Without a membership the leave marker alone is stored."""
    store = SqlStore(factory)
    m = await store.membership()
    if m.state == "off" and m.desired == "off" and m.pubkey is None:
        await store.update(left_day=datetime.now(UTC).date(), last_error_code=None)
        return {"requested": False, "state": "off"}
    await store.update(desired="leave")
    return {"requested": True, "state": m.state}


async def join(
    factory: async_sessionmaker[AsyncSession],
    env: Mapping[str, str],
    pseudonym: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Participant mode only: agree again after a leave or a refused enrolment (clears the marker
    and the error state, ingest re-joins with ``NETWORK_PSEUDONYM``). A member given a new
    ``pseudonym`` keeps its membership: the worker sends the new name to the hub."""
    settings = settings_of(env)
    if settings is None or not settings.participant:
        return {"joined": False, "reason": "not_participant"}, 2
    if not settings.enabled:
        return {"joined": False, "reason": "network_disabled"}, 2
    state, _ = participant.parse(settings.consent)
    if state != participant.VALID:
        return {"joined": False, "reason": state}, 2
    if pseudonym is not None and pseudonym_problem(pseudonym) is not None:
        return {"joined": False, "reason": "pseudonym_invalid"}, 2
    store = SqlStore(factory)
    m = await store.membership()
    if m.state == "error":
        await store.update(state="off", desired="off", last_error_code=None)
    elif m.state == "member" and pseudonym is not None and pseudonym != m.pseudonym:
        values: dict[str, Any] = {"pseudonym": pseudonym}
        if m.last_error_code in ("pseudonym_taken", "pseudonym_invalid"):
            values["last_error_code"] = None
        await store.update(**values)
    await store.update(left_day=None)
    return {"joined": True, "state": m.state}, 0


KEEP = object()  # an ``update`` argument that was not given


async def update(
    factory: async_sessionmaker[AsyncSession],
    env: Mapping[str, str],
    *,
    pseudonym: object = KEEP,
    country: object = KEEP,
    show_country: bool | None = None,
) -> tuple[dict[str, Any], int]:
    """Change the node name and the country of a member (or of a node that is joining).

    ``pseudonym`` and ``country`` are a string, ``None`` (remove it) or ``KEEP``. The values are
    checked like the API checks them; the identity guard runs in the worker before the hub sees
    the name, and the hub decides whether the name is free.
    """
    settings = settings_of(env)
    if settings is None or not settings.enabled:
        return {"updated": False, "reason": "network_disabled"}, 2
    store = SqlStore(factory)
    m = await store.membership()
    name = m.pseudonym
    if pseudonym is not KEEP:
        name = clean_pseudonym(pseudonym if isinstance(pseudonym, str) else None)
        if name is not None and pseudonym_problem(name) is not None:
            return {"updated": False, "reason": "pseudonym_invalid"}, 2
    code = m.country.strip() if m.country else None
    if country is not KEEP:
        code = (country if isinstance(country, str) else "").strip().upper() or None
        if code is not None and not valid_country(code):
            return {"updated": False, "reason": "country_invalid"}, 2
    show = bool(m.show_country) if show_country is None else show_country
    if show and code is None and show_country:
        return {"updated": False, "reason": "country_invalid"}, 2
    show = show and code is not None
    if m.desired != "member":
        # Not joined, left or refused: the caller keeps the values in .env for the next join.
        return {"updated": False, "reason": "not_member", "state": m.state}, 2
    old = (m.pseudonym, m.country.strip() if m.country else None, bool(m.show_country))
    new = (name, code, show)
    keys = ("pseudonym", "country", "show_country")
    changed = [k for k, a, b in zip(keys, old, new, strict=True) if a != b]
    if changed:
        values: dict[str, Any] = {"pseudonym": name, "country": code, "show_country": show}
        if "pseudonym" in changed and m.last_error_code in ("pseudonym_taken", "pseudonym_invalid"):
            values["last_error_code"] = None
        await store.update(**values)
    return {"updated": True, "state": m.state, "changed": changed}, 0


async def hub_epochs(
    factory: async_sessionmaker[AsyncSession],
    env: Mapping[str, str],
    *,
    reset: bool = False,
    key: str | None = None,
) -> tuple[dict[str, Any], int]:
    """``hub-epochs [show | reset [--key K]]``: the node-side hub epoch fence (M40).

    ``reset`` forgets the highest epoch seen (for every key, or one): only after a hub was rebuilt
    on purpose with a lower epoch and its operators said so. Restart ingest afterwards (the running
    worker keeps its fence in memory until then); ``just hub-epochs-reset`` does both. Public values
    only: hub keys and counters."""
    store = SqlHubEpochs(factory)
    settings = settings_of(env)
    pinned = set(settings.hub_keys) if settings is not None and settings.hub_configured else set()
    if reset:
        if key is not None and not HUB_KEY_TEXT.fullmatch(key):
            return {"reset": 0, "reason": "key_invalid"}, 2
        removed = await store.reset(key)
        log.warning("network hub epoch fence reset by the owner (%d row(s))", removed)
        return {"reset": removed, "restart": "ingest"}, 0 if removed or key is None else 1
    rows = await store.rows()
    return {
        "epochs": [
            {"hub_key": k, "epoch": e, "seen_at": _iso(at), "pinned": k in pinned}
            for k, e, at in rows
        ],
        "fence": max((e for k, e, _ in rows if k in pinned), default=0),
    }, 0


async def _run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    engine = create_engine()
    try:
        factory = create_session_factory(engine)
        if args.command == "status":
            doc = await build_status(factory, env, last_batch=args.last_batch)
            code = 0
        elif args.command == "leave":
            doc, code = await leave(factory), 0
        elif args.command == "hub-epochs":
            doc, code = await hub_epochs(
                factory, env, reset=args.action == "reset", key=getattr(args, "key", None)
            )
        elif args.command == "update":
            doc, code = await update(
                factory,
                env,
                pseudonym=None if args.no_pseudonym else (args.pseudonym or KEEP),
                country=None if args.no_country else (args.country or KEEP),
                show_country=args.show_country,
            )
        else:
            doc, code = await join(factory, env, args.pseudonym)
        sys.stdout.write(json.dumps(doc, sort_keys=True) + "\n")
        return code
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ingest.network.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="print the network status as JSON")
    status.add_argument("--json", action="store_true", help="accepted for clarity (always JSON)")
    status.add_argument("--last-batch", action="store_true", help="include the last batch body")
    sub.add_parser("leave", help="leave the network (the worker wipes and tells the hub)")
    he = sub.add_parser("hub-epochs", help="show or reset the hub epoch fence (M40)")
    hes = he.add_subparsers(dest="action", required=True)
    hes.add_parser("show", help="the highest epoch seen per hub key")
    hr = hes.add_parser(
        "reset", help="forget the fence (after a hub was rebuilt on purpose); restart ingest after"
    )
    hr.add_argument("--key", help="only this hub key (default: every key)")
    join_p = sub.add_parser("join", help="participant mode: agree again after a leave")
    join_p.add_argument("--pseudonym", help="a new pseudonym (a member keeps its membership)")
    upd = sub.add_parser("update", help="change the node name and the country of a member")
    name = upd.add_mutually_exclusive_group()
    name.add_argument("--pseudonym", help="the new node name")
    name.add_argument("--no-pseudonym", action="store_true", help="no name (shown as a number)")
    where = upd.add_mutually_exclusive_group()
    where.add_argument("--country", help="a two-letter country code")
    where.add_argument("--no-country", action="store_true", help="no country")
    shown = upd.add_mutually_exclusive_group()
    shown.add_argument("--show-country", dest="show_country", action="store_true", default=None)
    shown.add_argument("--hide-country", dest="show_country", action="store_false")
    args = parser.parse_args(argv)
    return asyncio.run(_run(args, dict(os.environ)))


if __name__ == "__main__":
    raise SystemExit(main())
