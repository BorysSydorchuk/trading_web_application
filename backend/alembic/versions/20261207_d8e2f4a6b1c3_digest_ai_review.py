"""Digest AI review (hand-written; owner 2026-12-07, digest AI redesign).

Adds ``digests.ai_review`` (JSONB NULL): the structured AI review of the period (status,
validated answer, grounding problems, the next focus with its measurable definition, model,
created_at). The old free-text ``ai_summary`` stays as it is. No backfill.
Downgrade drops the column.

Revision ID: d8e2f4a6b1c3
Revises: c5a9d2e7b314
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d8e2f4a6b1c3"
down_revision: str | Sequence[str] | None = "c5a9d2e7b314"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "digests",
        sa.Column("ai_review", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_digests_ai_review_is_object"),
        "digests",
        "ai_review IS NULL OR jsonb_typeof(ai_review) = 'object'",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_digests_ai_review_is_object"), "digests", type_="check")
    op.drop_column("digests", "ai_review")
