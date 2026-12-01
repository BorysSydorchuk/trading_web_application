"""Digest viewed date (hand-written; owner 2026-12-01, menu badge «Дайджести»).

Adds ``digests.viewed_at`` (timestamptz NULL): when the owner first opened the digest of a
closed period. One digest row is one period (unique kind + period_start), so this is per period
whatever account view was opened. Upgrade backfills it for the periods already closed: a digest
row exists only because its page was opened (openings were not recorded before), so old periods
do not flood the new badge. The backfill uses raw SQL and leaves ``updated_at`` unchanged.
Downgrade drops the column.

Revision ID: c5a9d2e7b314
Revises: f1a2b3c4d5e6
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5a9d2e7b314"
down_revision: str | Sequence[str] | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL = """
UPDATE digests
SET viewed_at = coalesce(reviewed_at, generated_at, created_at)
WHERE period_end < (now() AT TIME ZONE 'Europe/Brussels')::date
"""


def upgrade() -> None:
    op.add_column("digests", sa.Column("viewed_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(sa.text(_BACKFILL))


def downgrade() -> None:
    op.drop_column("digests", "viewed_at")
