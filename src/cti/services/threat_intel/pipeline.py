"""Feed fetch → research model → writer model → Report.

The browser never supplies content. Fetched items are stored by the server and
referred to by id; :mod:`cti.services.ai.outbound` builds and approves both
prompts from those rows. See
``docs/superpowers/specs/2026-11-29-threat-intel-one-click.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
from pydantic import ValidationError
from sqlalchemy import func, select

from cti.core.config import get_settings
from cti.models.ai_usage import AiAction
from cti.models.report import ContentFormat, ReportOrigin
from cti.models.threat_intel import ThreatIntelItem
from cti.models.tlp import Tlp
from cti.schemas.ai import AiModelRole
from cti.schemas.report import ReportCreate
from cti.services import ai_settings_service, audit, report_service
from cti.services.ai import gateway, outbound
from cti.services.threat_intel.feed_aggregator import FeedAggregator, FeedAggregatorError
from cti.services.tlp import hide_red_for, not_red_clause

if TYPE_CHECKING:
    import uuid
    from collections.abc import AsyncIterator, Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from cti.core.dependencies import AuthSubject
    from cti.schemas.ai import AiDefault, AiError
    from cti.services.ai.outbound_types import ApprovedOutbound

logger = logging.getLogger(__name__)

_PACKAGE_DIR = Path(__file__).resolve().parent
_SKILLS_DIR = _PACKAGE_DIR / "skills"
_TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)

#: One fetch at a time: the aggregator rewrites its whole state file. Held from
#: before the worker thread starts until the state is saved. Process-local,
#: which is enough for the single gunicorn worker the image runs.
_FETCH_GUARD = threading.Lock()

#: Sources whose URLs are fixed in code and public.
_BUILTIN_ITEM_TYPES = frozenset({"cve", "advisory"})


@dataclass(frozen=True, slots=True)
class FeedFetchResult:
    timestamp: str
    total_items: int
    items: list[dict[str, Any]]
    #: Persists "seen" markers. Call only once the items are stored: an item
    #: marked seen is never fetched again.
    commit_state: Callable[[], None]


@dataclass(frozen=True, slots=True)
class GenerateReportResult:
    report_id: uuid.UUID
    item_id: uuid.UUID
    title: str


class ThreatIntelError(Exception):
    def __init__(self, status_code: int, message: str, reason: str = "failed") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        #: Short code for audit summaries: never free text.
        self.reason = reason


class ProviderFailureError(Exception):
    """The provider call was made and failed."""

    def __init__(self, error: AiError) -> None:
        super().__init__(error.category.value)
        self.error = error


class _DeferredStateAggregator(FeedAggregator):
    """Leaves the state file alone until the caller has stored the items."""

    def _save_state(self) -> None:
        return None

    def commit_state(self) -> None:
        super()._save_state()  # type: ignore[no-untyped-call]


def list_skills() -> list[dict[str, str]]:
    return [
        {"id": path.stem, "title": _skill_title(path)} for path in sorted(_SKILLS_DIR.glob("*.md"))
    ]


def load_skill(skill_id: str) -> str:
    path = _SKILLS_DIR / f"{skill_id}.md"
    if not path.is_file() or path.resolve().parent != _SKILLS_DIR.resolve():
        raise ThreatIntelError(404, f"Unknown skill: {skill_id}")
    return path.read_text(encoding="utf-8")


def _skill_title(path: Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return path.stem


def resolve_paths(
    *,
    config_path: str | None = None,
    data_dir: str | None = None,
) -> tuple[Path, Path]:
    data = Path(data_dir) if data_dir else Path(get_settings().THREAT_INTEL_DATA_DIR)
    try:
        data.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Threat-intel data directory %s is not writable: %s", data, exc)
        raise ThreatIntelError(
            500,
            f"The threat-intel data directory is not writable ({exc.strerror}). "
            "Set THREAT_INTEL_DATA_DIR to a directory the server can write.",
            "data_dir_unwritable",
        ) from exc
    config = Path(config_path) if config_path else data / "config.json"
    if not config.is_file():
        example = _PACKAGE_DIR / "config.example.json"
        if not config_path and example.is_file():
            config.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            raise ThreatIntelError(
                409,
                "Threat-intel config not found. "
                "Copy config.example.json and set an NVD API key if desired.",
                "config_missing",
            )
    return config, data


# ── Feed items ─────────────────────────────────────────────────────────────


def safe_source_url(value: object) -> str | None:
    """An absolute http(s) URL fit to store on an item or Report, else ``None``."""
    return outbound.safe_http_url(value)


def _text(value: object, limit: int | None = None) -> str:
    """Storable text: PostgreSQL rejects NUL and lone surrogates."""
    if not isinstance(value, str):
        return ""
    cleaned = value.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    return cleaned if limit is None else cleaned[:limit]


def _source_label(value: object) -> str:
    """The feed's name. An unnamed feed is its URL: keep only the host, since a
    private feed's URL may carry a token."""
    label = _text(value, 2048)
    if "://" in label:
        try:
            label = urlsplit(label).hostname or "feed"
        except ValueError:
            label = "feed"
    return label[:255] or "feed"


def clean_item(raw: dict[str, Any], *, tlp: str | None) -> dict[str, Any]:
    """Column values for one aggregator item: typed, bounded and marked."""
    cve_id = _text(raw.get("cve_id"), 64) or None
    raw_score = raw.get("cvss_score")
    score: float | None = None
    if isinstance(raw_score, int | float) and not isinstance(raw_score, bool):
        score = float(raw_score) if math.isfinite(raw_score) else None
    item: dict[str, Any] = {
        "source_name": _source_label(raw.get("source")),
        "item_type": _text(raw.get("type"), 32) or "feed",
        "cve_id": cve_id,
        "title": _text(raw.get("title"), 1000).strip() or cve_id or "Untitled",
        "link": safe_source_url(raw.get("link")),
        "description": _text(raw.get("description"), 100_000),
        "severity": _text(raw.get("severity"), 32) or None,
        "cvss_score": score,
        "published": _text(raw.get("published"), 128) or None,
    }
    # The whole text is scanned, not only what is stored or sent.
    marking = outbound.feed_item_marking(
        tlp, _text(raw.get("title")), _text(raw.get("description")), item["source_name"]
    )
    item["tlp"] = marking.value if marking is not None else None
    identity = "\0".join(
        (item["source_name"], item["title"], item["link"] or "", item["published"] or "")
    )
    item["dedupe_key"] = hashlib.sha256(identity.encode()).hexdigest()
    return item


def _shipped_feed_urls() -> frozenset[str]:
    example = json.loads((_PACKAGE_DIR / "config.example.json").read_text(encoding="utf-8"))
    return frozenset(feed["url"] for feed in example["rss_feeds"])


def source_markings(config: dict[str, Any]) -> dict[str, str | None]:
    """Marking of each configured RSS feed, by the name the aggregator reports.

    An explicit valid ``"tlp"`` in the feed's config wins. Otherwise only the
    public feeds shipped with the application are TLP:CLEAR, matched by URL;
    any other feed is Unspecified, which ``EXTERNAL_AI`` refuses. Feeds sharing
    a name take the most restrictive marking.
    """
    shipped = _shipped_feed_urls()
    markings: dict[str, str | None] = {}
    for feed in config.get("rss_feeds", []):
        url = feed.get("url")
        name = feed.get("name", url)
        if "tlp" in feed:
            own: str | None = str(feed["tlp"]).strip().lower()
            if own not in {marking.value for marking in Tlp}:
                own = None
        else:
            own = Tlp.CLEAR.value if url in shipped else None
        if name in markings:
            # An Unspecified twin must not be hidden by a CLEAR one.
            pair = outbound.feed_item_marking(
                markings[name], f"TLP:{own}" if own is not None else "TLP:unspecified"
            )
            own = pair.value if pair is not None else None
        markings[name] = own
    return markings


def fetch_feeds(
    *,
    config_path: str | None = None,
    data_dir: str | None = None,
) -> FeedFetchResult:
    """Blocking: run it through :func:`collect_feeds`, never on the event loop."""
    config, data = resolve_paths(config_path=config_path, data_dir=data_dir)
    try:
        # Keep state next to the config by default.
        aggregator = _DeferredStateAggregator(str(config))
        # Prefer writing state under the data dir when the config uses a relative path.
        state_name = Path(aggregator.state_file).name
        aggregator.state_file = data / state_name
        aggregator.state = aggregator._load_state()

        report = aggregator.aggregate()
        # Drop bulky raw blobs.
        raw_items = [
            {k: v for k, v in item.items() if k != "raw"} for item in report.get("items", [])
        ]
        json_out = data / f"feed_report_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.json"
        aggregator.save_json_report({**report, "items": raw_items}, str(json_out))
    except FeedAggregatorError as exc:
        logger.error("Threat-intel feed configuration is unusable: %s", exc)
        raise ThreatIntelError(
            500, "The threat-intel feed configuration is missing or invalid.", "config_invalid"
        ) from exc
    except OSError as exc:
        logger.error("Threat-intel fetch failed: %s", exc)
        raise ThreatIntelError(
            500,
            f"Threat-intel fetch failed with an I/O error ({exc.strerror or type(exc).__name__}). "
            "Check that THREAT_INTEL_DATA_DIR is writable.",
            "io_error",
        ) from exc

    markings = source_markings(aggregator.config)
    items: dict[str, dict[str, Any]] = {}
    for raw in raw_items:
        if raw.get("type") in _BUILTIN_ITEM_TYPES:
            marking: str | None = Tlp.CLEAR.value
        else:
            marking = markings.get(str(raw.get("source")))
        item = clean_item(raw, tlp=marking)
        items.setdefault(item["dedupe_key"], item)

    return FeedFetchResult(
        timestamp=str(report.get("timestamp", "")),
        total_items=len(items),
        items=list(items.values()),
        commit_state=aggregator.commit_state,
    )


@asynccontextmanager
async def collect_feeds() -> AsyncIterator[FeedFetchResult]:
    """Fetch in a worker thread; hold the guard until the caller is done.

    A cancelled caller does not stop the thread, so in that case the guard is
    released only when the thread ends. No ``AsyncSession`` enters the thread.
    """
    if not _FETCH_GUARD.acquire(blocking=False):
        raise ThreatIntelError(409, "A feed fetch is already in progress.", "fetch_in_progress")
    task = asyncio.ensure_future(asyncio.to_thread(fetch_feeds))
    try:
        result = await asyncio.shield(task)
    except BaseException:
        if task.done():
            _FETCH_GUARD.release()
        else:

            def release(done: asyncio.Future[FeedFetchResult]) -> None:
                _FETCH_GUARD.release()
                if not done.cancelled() and done.exception() is not None:
                    logger.error("Abandoned feed fetch failed")

            task.add_done_callback(release)
        raise
    try:
        yield result
    finally:
        _FETCH_GUARD.release()


async def store_items(
    db: AsyncSession, items: Sequence[dict[str, Any]]
) -> tuple[list[ThreatIntelItem], int]:
    """Insert or update fetched items (no commit). Returns rows and new-row count."""
    keys = [item["dedupe_key"] for item in items]
    existing: dict[str, ThreatIntelItem] = {}
    for start in range(0, len(keys), 500):
        found = await db.scalars(
            select(ThreatIntelItem).where(ThreatIntelItem.dedupe_key.in_(keys[start : start + 500]))
        )
        existing.update({row.dedupe_key: row for row in found})
    rows: list[ThreatIntelItem] = []
    for item in items:
        row = existing.get(item["dedupe_key"])
        if row is None:
            row = ThreatIntelItem(**item)
            db.add(row)
        else:
            for name, value in item.items():
                setattr(row, name, value)
            row.fetched_at = datetime.now(UTC)
        rows.append(row)
    await db.flush()
    return rows, len(items) - len(existing)


def save_seen_state(result: FeedFetchResult) -> None:
    """Mark the items seen. If this fails they are only fetched (and updated) again."""
    try:
        result.commit_state()
    except OSError as exc:
        logger.error("Could not save threat-intel feed state: %s", exc)
        raise ThreatIntelError(
            500,
            "Items were stored, but the feed state could not be saved. "
            "Check that THREAT_INTEL_DATA_DIR is writable.",
            "state_unwritable",
        ) from exc


def visible_items(auth: AuthSubject, items: Sequence[ThreatIntelItem]) -> list[ThreatIntelItem]:
    if not hide_red_for(auth):
        return list(items)
    return [item for item in items if item.tlp != Tlp.RED.value]


def summarize_items(items: Sequence[ThreatIntelItem]) -> dict[str, dict[str, int]]:
    summary: dict[str, dict[str, int]] = {"by_source": {}, "by_type": {}, "by_severity": {}}
    for item in items:
        for group, value in (
            ("by_source", item.source_name),
            ("by_type", item.item_type),
            ("by_severity", item.severity or "N/A"),
        ):
            summary[group][value] = summary[group].get(value, 0) + 1
    return summary


async def list_items(
    db: AsyncSession, auth: AuthSubject, *, page: int, size: int
) -> tuple[list[ThreatIntelItem], int]:
    """Stored items, newest fetch first. API keys never see TLP:RED."""
    clauses = [not_red_clause(ThreatIntelItem.__table__.c.tlp)] if hide_red_for(auth) else []
    total = await db.scalar(select(func.count(ThreatIntelItem.id)).where(*clauses)) or 0
    rows = await db.scalars(
        select(ThreatIntelItem)
        .where(*clauses)
        .order_by(ThreatIntelItem.fetched_at.desc(), ThreatIntelItem.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return list(rows.all()), total


# ── Report generation ──────────────────────────────────────────────────────


def _title_from_markdown(content: str, fallback: str) -> str:
    match = _TITLE_RE.search(content)
    title = match.group(1).strip() if match else ""
    return (title or fallback)[:500]


def _summary_from_markdown(content: str) -> str | None:
    marker = "## Executive Summary"
    if marker not in content:
        return None
    body = content.split(marker, 1)[1]
    next_heading = re.search(r"\n##\s+", body)
    section = body[: next_heading.start()] if next_heading else body
    text = re.sub(r"\s+", " ", section).strip()
    return text[:2000] if text else None


async def _dispatch(
    db: AsyncSession,
    request: audit.AiRequestAudit,
    *,
    action: AiAction,
    approved: ApprovedOutbound,
    db_factory: gateway.SessionContextFactory,
) -> gateway.InferenceOutcome:
    """One audited provider call. Returns only a complete, non-empty answer."""
    await db.commit()  # Hold no transaction or connection during the provider call.
    try:
        outcome = await gateway.run_inference(
            db_factory,
            actor=request.actor,
            action=action,
            provider=approved.provider,
            model=approved.model,
            prompt=approved.content,
            approved=approved,
            retry_of=None,
            before_dispatch=request.begin,
        )
    except gateway.GatewayRejectionError as exc:
        await request.not_attempted(db, exc.status_code, exc.error.category.value)
        raise
    except BaseException:
        with anyio.CancelScope(shield=True):
            await request.finish_unexpected()
        raise
    if outcome.error is not None:
        await request.finish(outcome.error.category.value)
        raise ProviderFailureError(outcome.error)
    if getattr(outcome, "truncated", False):
        await request.finish("output_truncated")
        raise ThreatIntelError(
            502,
            "The model's answer was cut off at the max_output_tokens limit, so no report was "
            "saved. Raise max_output_tokens in the AI usage policy and try again.",
            "output_truncated",
        )
    if not outcome.ok or not outcome.text or not outcome.text.strip():
        await request.finish("empty_output")
        raise ThreatIntelError(
            502, "The model returned no text, so no report was saved.", "empty_output"
        )
    await request.finish(None)
    return outcome


async def _approved(
    db: AsyncSession,
    request: audit.AiRequestAudit,
    approval: Callable[[], Any],
) -> ApprovedOutbound:
    """Run an outbound approval; record a refusal as a failed ``ai.request``."""
    try:
        approved: ApprovedOutbound = await approval()
    except outbound.OutboundApprovalError as exc:
        await request.not_attempted(db, 403, exc.category)
        raise
    except outbound.FeedItemNotFoundError:
        await request.not_attempted(db, 404, "not_found")
        raise ThreatIntelError(404, "Feed item not found", "not_found") from None
    return approved


async def generate_report(
    db: AsyncSession,
    auth: AuthSubject,
    *,
    actor: audit.Actor,
    item_id: uuid.UUID,
    environment: str = "homelab",
    db_factory: gateway.SessionContextFactory | None = None,
) -> GenerateReportResult:
    """Research, write and save (no commit) a Report for one stored feed item.

    Research output lives only in this call. Nothing is saved unless both
    provider calls returned complete output.
    """
    factory = db_factory or gateway.independent_session
    created_by_id = auth.id
    research_sel = await ai_settings_service.get_role_selection(db, AiModelRole.RESEARCH)
    writer_sel = await ai_settings_service.get_role_selection(db, AiModelRole.WRITER)

    def request_audit(action: AiAction, selection: AiDefault) -> audit.AiRequestAudit:
        return audit.AiRequestAudit(
            actor,
            action.value,
            selection.provider,
            selection.model,
            extra={"item_id": str(item_id)},
        )

    request = request_audit(AiAction.THREAT_RESEARCH, research_sel)
    research_approval = await _approved(
        db,
        request,
        lambda: outbound.approve_feed_research(
            db, auth, research_sel.provider, research_sel.model, item_id
        ),
    )
    research_outcome = await _dispatch(
        db,
        request,
        action=AiAction.THREAT_RESEARCH,
        approved=research_approval,
        db_factory=factory,
    )
    research = outbound.feed_research(auth, research_approval, research_outcome)

    request = request_audit(AiAction.REPORT_WRITE, writer_sel)
    writer_approval = await _approved(
        db,
        request,
        lambda: outbound.approve_feed_writer(
            db, auth, writer_sel.provider, writer_sel.model, research, environment=environment
        ),
    )
    writer_outcome = await _dispatch(
        db,
        request,
        action=AiAction.REPORT_WRITE,
        approved=writer_approval,
        db_factory=factory,
    )

    body = _text(outbound.strip_telemetry_footer(writer_outcome.text or ""))
    item = await db.get(ThreatIntelItem, item_id)
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        create = ReportCreate(
            title=_title_from_markdown(body, item.title if item else "Threat intel report"),
            origin=ReportOrigin.INTERNAL,
            source_name="Threat Intel Pipeline",
            published_at=now,
            summary=_summary_from_markdown(body),
            source_url=safe_source_url(item.link) if item else None,
            content=body,
            content_format=ContentFormat.MARKDOWN,
            is_ai_generated=True,
            ai_provider=writer_sel.provider.value,
            ai_model=writer_sel.model,
            ai_generated_at=now,
        )
    except ValidationError:
        # Never echo it: pydantic errors quote the model's output.
        raise ThreatIntelError(
            502, "The model's report could not be saved.", "invalid_report"
        ) from None
    report = await report_service.create_report(db, create, created_by_id=created_by_id)
    return GenerateReportResult(report_id=report.id, item_id=item_id, title=report.title)
