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
from types import NoneType
from typing import TYPE_CHECKING, Any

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
from cti.services.ai import feed_text, gateway, outbound
from cti.services.ai.base import make_ai_error
from cti.services.threat_intel import kev
from cti.services.threat_intel.feed_aggregator import (
    FeedAggregationCancelledError,
    FeedAggregator,
    FeedAggregatorError,
)
from cti.services.threat_intel.feed_config import (
    FeedConfigError,
    FetchedMarkings,
    load_config,
    source_label,
    storable,
)
from cti.services.threat_intel.report_text import summary_from_markdown
from cti.services.tlp import hide_red_for, not_red_clause

if TYPE_CHECKING:
    import uuid
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from cti.core.dependencies import AuthSubject
    from cti.schemas.ai import AiDefault, AiError
    from cti.services.ai.outbound_types import ApprovedOutbound

logger = logging.getLogger(__name__)

_PACKAGE_DIR = Path(__file__).resolve().parent
_SKILLS_DIR = _PACKAGE_DIR / "skills"
_TITLE_RE = re.compile(r"^#[ \t]+(.+)$", re.MULTILINE)

#: One fetch at a time: the aggregator rewrites its whole state file. Held from
#: before the worker thread starts until the state is saved. Process-local,
#: which is enough for the single gunicorn worker the image runs.
_FETCH_GUARD = threading.Lock()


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
    #: The item's KEV status; for the audit log.
    kev_status: str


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
    """A credential-free absolute http(s) URL fit to store, else ``None``."""
    return feed_text.safe_http_url(value)


def _score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        score = float(value)
    except OverflowError:  # An integer too large for a float.
        return None
    return score if math.isfinite(score) else None


def _categories(raw: Mapping[str, Any]) -> list[str]:
    """RSS categories. They are not stored or sent, but may carry the marking."""
    entry = raw.get("raw")
    tags = entry.get("tags") if isinstance(entry, dict) else None
    texts: list[str] = []
    for tag in tags if isinstance(tags, list) else ():
        if isinstance(tag, dict):
            scheme, term, label = (storable(tag.get(key)) for key in ("scheme", "term", "label"))
            # <category domain="TLP">RED</category> splits the marking.
            texts.extend((f"{scheme}:{term}" if scheme else term, label))
    return texts


def clean_item(raw: Mapping[str, Any], *, tlp: str | None) -> dict[str, Any]:
    """Column values for one aggregator item: typed, bounded and marked."""
    cve_id = storable(raw.get("cve_id"), 64) or None
    item: dict[str, Any] = {
        "source_name": source_label(raw.get("source")),
        "item_type": storable(raw.get("type"), 32) or "feed",
        "cve_id": cve_id,
        "title": storable(raw.get("title"), 1000).strip() or cve_id or "Untitled",
        "link": safe_source_url(raw.get("link")),
        "description": storable(raw.get("description"), 100_000),
        "severity": storable(raw.get("severity"), 32) or None,
        "cvss_score": _score(raw.get("cvss_score")),
        "published": storable(raw.get("published"), 128) or None,
    }
    # The whole text is scanned, not only what is stored or sent.
    scanned = ("source", "type", "cve_id", "title", "link", "description", "severity", "published")
    marking = feed_text.feed_item_marking(
        tlp, *(storable(raw.get(key)) for key in scanned), *_categories(raw)
    )
    item["tlp"] = marking.value if marking is not None else None
    identity = "\0".join(
        (item["source_name"], item["title"], item["link"] or "", item["published"] or "")
    )
    item["dedupe_key"] = hashlib.sha256(identity.encode()).hexdigest()
    return item


def fetch_feeds(
    *,
    config_path: str | None = None,
    data_dir: str | None = None,
    on_start: Callable[[FeedAggregator], None] | None = None,
) -> FeedFetchResult:
    """Blocking: run it through :func:`collect_feeds`, never on the event loop.

    ``on_start`` is given the aggregator before it reads any feed.
    """
    try:
        config, data = resolve_paths(config_path=config_path, data_dir=data_dir)
        load_config(config)
        # Keep state next to the config by default.
        aggregator = FeedAggregator(str(config))
        # Prefer writing state under the data dir when the config uses a relative path.
        state_name = Path(aggregator.state_file).name
        aggregator.state_file = data / state_name
        aggregator.state = aggregator._load_state()
        if on_start is not None:
            on_start(aggregator)

        report = aggregator.aggregate(save_state=False)
        raw_items = report.get("items", [])
        json_out = data / f"feed_report_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.json"
        # Drop bulky raw blobs.
        saved = [
            {
                **{key: value for key, value in item.items() if key != "raw"},
                "link": safe_source_url(item.get("link")),
            }
            for item in raw_items
        ]
        aggregator.save_json_report({**report, "items": saved}, str(json_out))
    except FeedConfigError as exc:
        # Names the key at fault, never a value or a path.
        logger.error("Threat-intel feed configuration is unusable: %s", exc)
        raise ThreatIntelError(
            500, f"The threat-intel feed configuration is invalid: {exc}.", "config_invalid"
        ) from None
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

    markings = FetchedMarkings(aggregator.config)
    items: dict[str, dict[str, Any]] = {}
    for raw in raw_items:
        item = clean_item(raw, tlp=markings.of(raw))
        twin = items.setdefault(item["dedupe_key"], item)
        twin["tlp"] = _tighter(twin["tlp"], item["tlp"])

    return FeedFetchResult(
        timestamp=str(report.get("timestamp", "")),
        total_items=len(items),
        items=list(items.values()),
        commit_state=aggregator.commit_state,
    )


def _tighter(first: str | None, second: str | None) -> str | None:
    marking = feed_text.tightest(
        feed_text.feed_item_marking(first), feed_text.feed_item_marking(second)
    )
    return None if marking is None else marking.value


@asynccontextmanager
async def collect_feeds() -> AsyncIterator[FeedFetchResult]:
    """Fetch in a worker thread; hold the guard until the caller is done.

    A cancelled caller cancels the aggregator, but cannot stop the thread, so the
    guard is released only when the thread ends. No ``AsyncSession`` enters it.
    """
    if not _FETCH_GUARD.acquire(blocking=False):
        raise ThreatIntelError(409, "A feed fetch is already in progress.", "fetch_in_progress")
    aggregators: list[FeedAggregator] = []
    given_up = threading.Event()

    def on_start(aggregator: FeedAggregator) -> None:
        aggregators.append(aggregator)
        if given_up.is_set():  # Before there was an aggregator to cancel.
            aggregator.cancel()

    task = asyncio.ensure_future(asyncio.to_thread(fetch_feeds, on_start=on_start))
    try:
        result = await asyncio.shield(task)
    except BaseException:
        if task.done():
            _FETCH_GUARD.release()
        else:
            given_up.set()
            for aggregator in aggregators:
                aggregator.cancel()

            def release(done: asyncio.Future[FeedFetchResult]) -> None:
                _FETCH_GUARD.release()
                if not done.cancelled() and not isinstance(
                    done.exception(), (NoneType, FeedAggregationCancelledError)
                ):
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
            # A refetch may tighten a marking, never loosen it.
            for name, value in {**item, "tlp": _tighter(row.tlp, item["tlp"])}.items():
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
    """One line of visible text: the first level-one heading, or ``fallback``."""
    match = _TITLE_RE.search(content)
    for candidate in (match.group(1) if match else "", fallback, "Threat intel report"):
        title = " ".join(feed_text.strip_invisible(candidate).split())[:500].strip()
        if feed_text.answer_text(title):
            return title
    raise AssertionError("unreachable: the last candidate is readable")


def _log_failure(
    action: AiAction, category: str, outcome: gateway.InferenceOutcome, detail: str = ""
) -> None:
    """Enough to diagnose a failed call: codes and counts, never content or URLs."""
    web = outcome.web
    logger.warning(
        "AI %s failed: category=%s stop_reason=%s tool_errors=%s searches=%s fetches=%s %s",
        action.value,
        category,
        outcome.stop_reason,
        ",".join(web.tool_errors) or "none" if web else None,
        web.searches if web else None,
        web.fetches if web else None,
        detail,
    )


async def _dispatch(
    db: AsyncSession,
    request: audit.AiRequestAudit,
    *,
    action: AiAction,
    auth: AuthSubject,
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
            recheck=lambda session: outbound.recheck_feed_approval(session, auth, approved),
        )
    except gateway.GatewayRejectionError as exc:
        await request.not_attempted(db, exc.status_code, exc.error.category.value)
        raise
    except gateway.PreDispatchTimeoutError as exc:
        await request.not_sent(db, exc.status_code, gateway.PRE_DISPATCH_TIMEOUT)
        raise
    except outbound.OutboundApprovalError as exc:  # Changed since the approval.
        await request.not_sent(db, 403, exc.category)
        raise
    except outbound.FeedItemNotFoundError:
        await request.not_sent(db, 404, "not_found")
        raise ThreatIntelError(404, "Feed item not found", "not_found") from None
    except BaseException:
        await request.finish_unexpected()
        raise
    counts: dict[str, object] = {}
    if outcome.web is not None:
        counts = {"searches": outcome.web.searches, "fetches": outcome.web.fetches}

    async def failed(code: str, detail: str = "") -> None:
        _log_failure(action, code, outcome, detail)
        await request.finish(code, counts)

    if outcome.error is not None:
        # The message is one of our own fixed texts, with the HTTP status.
        await failed(outcome.error.category.value, outcome.error.message)
        raise ProviderFailureError(outcome.error)
    if outcome.truncated:
        await failed("output_truncated")
        raise ThreatIntelError(
            502,
            "The model's answer was cut off at the max_output_tokens limit, so no report was "
            "saved. Raise max_output_tokens in the AI usage policy and try again.",
            "output_truncated",
        )
    if outcome.incomplete is not None:
        await failed(outcome.incomplete.value)
        raise ProviderFailureError(make_ai_error(outcome.incomplete))
    if not outcome.ok or not feed_text.answer_text(outcome.text):
        await failed("empty_output")
        raise ThreatIntelError(
            502, "The model returned no text, so no report was saved.", "empty_output"
        )
    await request.finish(None, counts)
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
            extra={
                "item_id": str(item_id),
                **({"web_tools": True} if action is AiAction.THREAT_RESEARCH else {}),
            },
        )

    candidate = await db.get(ThreatIntelItem, item_id)
    if candidate is not None and kev.cve_ids(
        candidate.cve_id, candidate.title, candidate.description
    ):
        await db.commit()  # Hold no transaction while CISA is asked.
        await kev.refresh()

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
        auth=auth,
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
        auth=auth,
        approved=writer_approval,
        db_factory=factory,
    )

    body = storable(feed_text.answer_text(writer_outcome.text))
    item = await db.get(ThreatIntelItem, item_id)
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        create = ReportCreate(
            title=_title_from_markdown(body, item.title if item else "Threat intel report"),
            origin=ReportOrigin.INTERNAL,
            source_name="Threat Intel Pipeline",
            published_at=now,
            summary=summary_from_markdown(body),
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
    ai_kev = json.loads(research.kev)
    report = await report_service.create_report(
        db,
        create,
        created_by_id=created_by_id,
        ai_sources=research.sources,
        ai_kev=ai_kev,
    )
    return GenerateReportResult(
        report_id=report.id, item_id=item_id, title=report.title, kev_status=ai_kev["status"]
    )
