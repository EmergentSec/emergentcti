"""Feed items the server fetched from configured threat-intel feeds (#44).

Rows are written only by :mod:`cti.services.threat_intel.pipeline` after a
server-side fetch. No endpoint accepts item content, so a row id is proof that
the text came from a configured feed. The text itself is untrusted.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, DateTime, Float, Index, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from cti.models.base import Base
from cti.models.tlp import TLP_COLUMN_LENGTH, tlp_check_sql


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ThreatIntelItem(Base):
    __tablename__ = "threat_intel_items"
    __table_args__ = (
        CheckConstraint(tlp_check_sql("tlp"), name="ck_threat_intel_items_tlp"),
        Index("ix_threat_intel_items_dedupe_key", "dedupe_key", unique=True),
        Index("ix_threat_intel_items_fetched_at", "fetched_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    #: SHA-256 over source, title, link and published date: one row per item.
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    item_type: Mapped[str] = mapped_column(String(32), nullable=False)
    cve_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    link: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cvss_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: As the feed wrote it: not reliably parseable.
    published: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: Effective marking at fetch time; NULL = Unspecified, never sent to an AI.
    tlp: Mapped[str | None] = mapped_column(String(TLP_COLUMN_LENGTH), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, server_default=func.now()
    )

    def __repr__(self) -> str:
        # Never the text: it is untrusted and logs are not the place for it.
        return f"<ThreatIntelItem(id={self.id}, item_type={self.item_type!r})>"
