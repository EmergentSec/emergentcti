"""add reports.ai_sources

Revision ID: 015
Revises: 014
Create Date: 2026-11-30

The pages an AI-generated report's research tools returned: a JSON list of at
most 20 strings, written only by the threat-intel pipeline. NULL means not
recorded, as for every existing report. The downgrade drops the column.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "015"
down_revision: str | None = "014"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

_OLD = "is_ai_generated OR (ai_provider IS NULL AND ai_model IS NULL AND ai_generated_at IS NULL)"
_NEW = (
    "is_ai_generated OR "
    "(ai_provider IS NULL AND ai_model IS NULL AND ai_generated_at IS NULL "
    "AND ai_sources IS NULL)"
)


def upgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.add_column(sa.Column("ai_sources", sa.JSON(), nullable=True))
        batch.drop_constraint("ck_reports_ai_provenance", type_="check")
        batch.create_check_constraint("ck_reports_ai_provenance", _NEW)
        batch.create_check_constraint(
            "ck_reports_ai_sources", "ai_sources IS NULL OR json_array_length(ai_sources) <= 20"
        )


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.drop_constraint("ck_reports_ai_sources", type_="check")
        batch.drop_constraint("ck_reports_ai_provenance", type_="check")
        batch.drop_column("ai_sources")
        batch.create_check_constraint("ck_reports_ai_provenance", _OLD)
