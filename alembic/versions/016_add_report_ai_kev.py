"""add reports.ai_kev

Revision ID: 016
Revises: 015
Create Date: 2026-11-30

The CISA KEV result this application looked up for an AI-generated report,
written only by the threat-intel pipeline. NULL means not recorded, as for
every existing report. The downgrade drops the column.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

_OLD = (
    "is_ai_generated OR "
    "(ai_provider IS NULL AND ai_model IS NULL AND ai_generated_at IS NULL "
    "AND ai_sources IS NULL)"
)
_NEW = (
    "is_ai_generated OR "
    "(ai_provider IS NULL AND ai_model IS NULL AND ai_generated_at IS NULL "
    "AND ai_sources IS NULL AND ai_kev IS NULL)"
)


def upgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.add_column(sa.Column("ai_kev", sa.JSON(), nullable=True))
        batch.drop_constraint("ck_reports_ai_provenance", type_="check")
        batch.create_check_constraint("ck_reports_ai_provenance", _NEW)


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.drop_constraint("ck_reports_ai_provenance", type_="check")
        batch.drop_column("ai_kev")
        batch.create_check_constraint("ck_reports_ai_provenance", _OLD)
