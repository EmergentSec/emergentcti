"""API schemas for the threat-intel pipeline."""

# Pydantic resolves these annotations at runtime.
# ruff: noqa: TC001, TC003
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from cti.models.tlp import Tlp


class ThreatIntelSkill(BaseModel):
    id: str
    title: str


class ThreatIntelSkillBody(BaseModel):
    id: str
    title: str
    content: str


class ThreatIntelItemOut(BaseModel):
    """A server-held feed item. The text is untrusted."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source_name: str
    item_type: str
    cve_id: str | None
    title: str
    link: str | None
    description: str
    severity: str | None
    cvss_score: float | None
    published: str | None
    tlp: Tlp | None
    fetched_at: datetime

    @field_validator("fetched_at")
    @classmethod
    def _as_utc(cls, value: datetime) -> datetime:
        # SQLite returns naive datetimes; every stored timestamp is UTC.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class FeedFetchResponse(BaseModel):
    timestamp: str
    total_items: int
    summary: dict[str, dict[str, int]]
    items: list[ThreatIntelItemOut]


class ThreatIntelItemPage(BaseModel):
    items: list[ThreatIntelItemOut]
    total: int
    page: int
    size: int


class GenerateReportRequest(BaseModel):
    """Names a stored item. Content fields are rejected, not ignored."""

    model_config = ConfigDict(extra="forbid")

    item_id: uuid.UUID
    environment: Literal["homelab"] = "homelab"


class GenerateReportResponse(BaseModel):
    report_id: uuid.UUID
    item_id: uuid.UUID
    title: str
