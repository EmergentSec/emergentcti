"""add server-held threat-intel feed items

Revision ID: 013
Revises: 012
Create Date: 2026-11-29

A separate revision rather than an extension of 012: an instance that already
ran 012 from the PR branch would never get a table added to it afterwards.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "013"
down_revision: str | None = "012"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

# Frozen copy of the allowed values: migrations must not import app code.
_TLP = "'clear', 'green', 'amber', 'amber+strict', 'red'"


def upgrade() -> None:
    op.create_table(
        "threat_intel_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("dedupe_key", sa.String(64), nullable=False),
        sa.Column("source_name", sa.String(255), nullable=False),
        sa.Column("item_type", sa.String(32), nullable=False),
        sa.Column("cve_id", sa.String(64), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("link", sa.String(2048), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("severity", sa.String(32), nullable=True),
        sa.Column("cvss_score", sa.Float(), nullable=True),
        sa.Column("published", sa.String(128), nullable=True),
        sa.Column("tlp", sa.String(16), nullable=True),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(f"tlp IS NULL OR tlp IN ({_TLP})", name="ck_threat_intel_items_tlp"),
    )
    op.create_index(
        "ix_threat_intel_items_dedupe_key", "threat_intel_items", ["dedupe_key"], unique=True
    )
    op.create_index("ix_threat_intel_items_fetched_at", "threat_intel_items", ["fetched_at"])


def downgrade() -> None:
    op.drop_table("threat_intel_items")
