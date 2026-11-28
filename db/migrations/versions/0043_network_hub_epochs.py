"""The node-side hub epoch fence, kept across restarts (M40 follow-up).

Revision ID: 0043
Revises: 0042

* ``network_hub_epochs``: one row per pinned hub key, with the highest epoch that key signed in a
  ``GET /v1/info?role=1`` answer. Written by the ingest network worker; loaded before its first
  hub call, so a restarted node with several hubs never uses an unfenced old primary that reports
  a lower epoch. Rows of keys that are no longer pinned are deleted on the next write.

Public values only (a hub's public key and a counter). A node with one hub never writes a row.
Safe on a large database: a new, tiny table.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE network_hub_epochs (
            hub_key text PRIMARY KEY CHECK (hub_key ~ '^[A-Za-z0-9_-]{43}$'),
            epoch bigint NOT NULL CHECK (epoch BETWEEN 0 AND 2147483647),
            seen_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS network_hub_epochs")
