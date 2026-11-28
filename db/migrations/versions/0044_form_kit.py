"""Reports submitted together in one form kit (M38 section 6.11).

Revision ID: 0044
Revises: 0043

The form queue shows one kit per provider, and "Submitted" on it marks every report of the kit
sent at once. The kit's ``ref <token>`` is the token of its first report only, so a reply that
quotes it matched that report and left the others without an outcome.

* ``abuse_reports.form_kit``: an id shared by the reports the owner submitted together in one
  kit. The API sets it in the same update that marks a form report sent by form, once
  (``abuse_reports_form_kit_guard``); nothing changes it afterwards. Ingest reads it: the
  outcome of a report is computed from the replies of every report of its kit, and a verified
  reply links the sources it names in each of them.
* Backfill: reports already sent by form in one action (same ``sent_at`` and ``sent_by``, more
  than one report) get a shared id, derived from those two values (deterministic, so a rescan
  of the grouped subquery gives every report of a kit the same id), so replies to kits
  submitted before this version count for the whole kit too.

Safe on a large database: one nullable column with no default on a small table (no rewrite),
a partial index on the rows that have it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIT_GUARD = """
CREATE OR REPLACE FUNCTION abuse_reports_form_kit_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.form_kit IS DISTINCT FROM OLD.form_kit AND NOT (
        OLD.form_kit IS NULL AND OLD.status <> 'sent' AND NEW.status = 'sent'
        AND NEW.sent_via = 'form'
    ) THEN
        RAISE EXCEPTION 'form_kit is set once, when a report is submitted by form'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE abuse_reports ADD COLUMN form_kit uuid "
        "CONSTRAINT ck_abuse_reports_form_kit CHECK (form_kit IS NULL OR sent_via = 'form')"
    )
    op.execute(
        """
        UPDATE abuse_reports r SET form_kit = k.kit
        FROM (
            SELECT sent_at, sent_by,
                   md5(sent_at::text || '|' || coalesce(sent_by, ''))::uuid AS kit
            FROM abuse_reports
            WHERE sent_via = 'form' AND sent_at IS NOT NULL
            GROUP BY sent_at, sent_by HAVING count(*) > 1
        ) k
        WHERE r.sent_via = 'form' AND r.sent_at = k.sent_at
          AND r.sent_by IS NOT DISTINCT FROM k.sent_by
        """
    )
    op.execute(
        "CREATE INDEX ix_abuse_reports_form_kit ON abuse_reports (form_kit) "
        "WHERE form_kit IS NOT NULL"
    )
    op.execute(KIT_GUARD)
    op.execute(
        "CREATE TRIGGER abuse_reports_form_kit_guard BEFORE UPDATE ON abuse_reports "
        "FOR EACH ROW EXECUTE FUNCTION abuse_reports_form_kit_guard()"
    )


def downgrade() -> None:
    # Older code reads replies per report: the kit link is only lost, nothing else changes.
    op.execute("DROP TRIGGER IF EXISTS abuse_reports_form_kit_guard ON abuse_reports")
    op.execute("DROP FUNCTION IF EXISTS abuse_reports_form_kit_guard()")
    op.execute("DROP INDEX IF EXISTS ix_abuse_reports_form_kit")
    op.execute("ALTER TABLE abuse_reports DROP COLUMN IF EXISTS form_kit")
