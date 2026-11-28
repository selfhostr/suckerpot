"""Hub fallback (design M40): the promotion epoch and the node's SuckerPot version.

Revision ID: h0014
Revises: h0013

``hub_epoch``: one row. ``epoch`` starts at 1 and goes up by one on each ``hub-admin promote``;
``promoted_at`` is the time of the last promotion. It replicates to a standby, which therefore
reports the epoch of the primary it follows. Nodes refuse an active hub with a lower epoch than
one they have seen (an old primary that came back without a fence). ``timeline`` is the
PostgreSQL timeline the row was written on: a writable database whose current timeline differs
has not finished a promotion and stays a standby (hub/hub/standby.py). No node data.

``nodes.software``: the SuckerPot release a node last sent with an accepted batch
(``POST /v1/observations?version=``), normalised (``0.16.0``). Null for older nodes and dev builds.
"""

from __future__ import annotations

from alembic import op

revision = "h0014"
down_revision = "h0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE hub_epoch (
            id smallint PRIMARY KEY CHECK (id = 1),
            epoch integer NOT NULL CHECK (epoch >= 1),
            promoted_at timestamptz,
            timeline integer
        )
        """
    )
    # Migrations run on the primary only (a replica refuses them), so the timeline is known here.
    op.execute(
        "INSERT INTO hub_epoch (id, epoch, timeline) VALUES (1, 1, "
        "('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::int)"
    )
    op.execute("ALTER TABLE nodes ADD COLUMN software text")


def downgrade() -> None:
    op.execute("ALTER TABLE nodes DROP COLUMN IF EXISTS software")
    op.execute("DROP TABLE IF EXISTS hub_epoch")
