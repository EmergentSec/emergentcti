"""raise the default AI output limit

Revision ID: 014
Revises: 013
Create Date: 2026-11-30

1,024 tokens cut reports off. The column default becomes 16,000, and so does the
existing row if no admin ever changed it. That is known only when the row still
holds 1,024, its ``updated_at`` is recent, and no ``ai_usage_policy.update``
event exists: every policy update sets ``updated_at`` and writes that event in
one transaction, and audit events are kept at least 30 days. Any other row is
left alone. The downgrade restores the column default only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from alembic import op

revision: str = "014"
down_revision: str | None = "013"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

#: Below the 30-day minimum of AUDIT_RETENTION_DAYS.
LOOK_BACK_DAYS = 29
_OLD, _NEW = 1024, 16000

_policy = sa.table(
    "ai_usage_policy",
    sa.column("id", sa.Integer),
    sa.column("max_output_tokens", sa.Integer),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)
_audit = sa.table("audit_events", sa.column("action", sa.String))


def _set_default(value: int) -> None:
    with op.batch_alter_table("ai_usage_policy") as batch:
        batch.alter_column(
            "max_output_tokens",
            existing_type=sa.Integer(),
            existing_nullable=False,
            server_default=str(value),
        )


def upgrade() -> None:
    _set_default(_NEW)
    updates = sa.select(sa.literal(1)).where(_audit.c.action == "ai_usage_policy.update")
    op.execute(
        _policy.update()
        .where(
            _policy.c.id == 1,
            _policy.c.max_output_tokens == _OLD,
            _policy.c.updated_at > datetime.now(UTC) - timedelta(days=LOOK_BACK_DAYS),
            ~sa.exists(updates.select_from(_audit)),
        )
        .values(max_output_tokens=_NEW)
    )


def downgrade() -> None:
    _set_default(_OLD)
