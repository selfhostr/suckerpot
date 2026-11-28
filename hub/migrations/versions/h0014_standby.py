"""Hub fallback (design M40): the promotion epoch and the node's SuckerPot version.

Revision ID: h0014
Revises: h0013

``hub_epoch``: one row. ``epoch`` starts at 1 and goes up by one on each ``hub-admin promote``;
``promoted_at`` is the time of the last promotion. It replicates to a standby, which therefore
reports the epoch of the primary it follows. Nodes refuse an active hub with a lower epoch than
one they have seen (an old primary that came back without a fence). No node data.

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
            promoted_at timestamptz
        )
        """
    )
    op.execute("INSERT INTO hub_epoch (id, epoch) VALUES (1, 1)")
    op.execute("ALTER TABLE nodes ADD COLUMN software text")


def downgrade() -> None:
    op.execute("ALTER TABLE nodes DROP COLUMN IF EXISTS software")
    op.execute("DROP TABLE IF EXISTS hub_epoch")
