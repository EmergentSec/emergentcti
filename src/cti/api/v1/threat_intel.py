"""Threat-intel feed fetch and one-click AI report generation endpoints."""
# ruff: noqa: B008, TC001, TC002

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from cti.api.v1.ai_outbound import require_interactive_user
from cti.core.database import get_db
from cti.core.dependencies import AuthSubject, require_admin
from cti.models.threat_intel import ThreatIntelItem
from cti.models.user import User
from cti.schemas.ai import AiError, AiErrorCategory
from cti.schemas.threat_intel import (
    FeedFetchResponse,
    GenerateReportRequest,
    GenerateReportResponse,
    ThreatIntelItemOut,
    ThreatIntelItemPage,
    ThreatIntelSkill,
    ThreatIntelSkillBody,
)
from cti.services import ai_settings_service, audit
from cti.services.ai import gateway, outbound
from cti.services.ai.base import make_ai_error
from cti.services.threat_intel import pipeline

router = APIRouter()
logger = logging.getLogger(__name__)

_GENERATE = "threat_intel.generate_report"
_FETCH = "threat_intel.fetch"


def _items_out(items: list[ThreatIntelItem]) -> list[ThreatIntelItemOut]:
    return [ThreatIntelItemOut.model_validate(item) for item in items]


def _ai_error(status_code: int, error: AiError) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=error.model_dump(mode="json"))


async def _record_failure(
    db: AsyncSession,
    actor: audit.Actor,
    action: str,
    *,
    resource_id: str | None,
    status: int,
    reason: str,
) -> None:
    """Record a failed attempt: a short reason code, never an error message."""
    await db.rollback()
    await audit.write_failure(
        audit.record_independent(
            actor=actor,
            action=action,
            resource_type="threat_intel",
            resource_id=resource_id,
            outcome=audit.AuditOutcome.FAILED,
            summary={"reason": reason, "status": status},
            strict=False,
        )
    )


async def _unexpected(
    db: AsyncSession, actor: audit.Actor, action: str, resource_id: str, exc: Exception
) -> HTTPException:
    """Record an unforeseen failure; return the response to raise.

    Only the exception's class is logged: its message may quote feed text,
    model output or SQL parameters.
    """
    logger.error("%s failed unexpectedly: %s", action, type(exc).__name__)
    await _record_failure(
        db, actor, action, resource_id=resource_id, status=500, reason="internal_error"
    )
    return HTTPException(
        status_code=500, detail="The request failed unexpectedly. See the server log."
    )


@router.get("/skills", response_model=list[ThreatIntelSkill])
async def list_skills(
    _auth: AuthSubject = Depends(require_admin),
) -> list[ThreatIntelSkill]:
    return [ThreatIntelSkill.model_validate(item) for item in pipeline.list_skills()]


@router.get("/skills/{skill_id}", response_model=ThreatIntelSkillBody)
async def get_skill(
    skill_id: str,
    _auth: AuthSubject = Depends(require_admin),
) -> ThreatIntelSkillBody:
    try:
        content = pipeline.load_skill(skill_id)
    except pipeline.ThreatIntelError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    title = content.splitlines()[0].lstrip("# ").strip() if content else skill_id
    return ThreatIntelSkillBody(id=skill_id, title=title, content=content)


@router.get("/items", response_model=ThreatIntelItemPage)
async def list_items(
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    auth: AuthSubject = Depends(require_admin),
) -> ThreatIntelItemPage:
    items, total = await pipeline.list_items(db, auth, page=page, size=size)
    return ThreatIntelItemPage(items=_items_out(items), total=total, page=page, size=size)


@router.post("/fetch", response_model=FeedFetchResponse)
async def fetch_feeds(
    db: AsyncSession = Depends(get_db),
    auth: AuthSubject = Depends(audit.audited_admin(_FETCH, "threat_intel")),
) -> FeedFetchResponse:
    actor = audit.actor_from_auth(auth)
    await db.commit()  # Hold no transaction while the feeds are read.
    try:
        async with pipeline.collect_feeds() as result:
            rows, new_items = await pipeline.store_items(db, result.items)
            audit.record(
                db,
                actor=actor,
                action=_FETCH,
                resource_type="threat_intel",
                resource_id="fetch",
                summary={"total_items": len(rows), "new_items": new_items},
            )
            await db.commit()
            pipeline.save_seen_state(result)
    except pipeline.ThreatIntelError as exc:
        await _record_failure(
            db,
            actor,
            _FETCH,
            resource_id="fetch",
            status=exc.status_code,
            reason=exc.reason,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except Exception as exc:
        raise await _unexpected(db, actor, _FETCH, "fetch", exc) from None
    visible = pipeline.visible_items(auth, rows)
    return FeedFetchResponse(
        timestamp=result.timestamp,
        total_items=len(visible),
        summary=pipeline.summarize_items(visible),
        items=_items_out(visible),
    )


async def _interactive_admin(
    auth: AuthSubject = Depends(audit.audited_admin(_GENERATE, "threat_intel")),
) -> User:
    """An admin's own session: the click is the authorization to send the item."""
    return await require_interactive_user(auth)


@router.post("/generate-report", response_model=GenerateReportResponse)
async def generate_report(
    data: GenerateReportRequest,
    db: AsyncSession = Depends(get_db),
    auth: User = Depends(_interactive_admin),
) -> GenerateReportResponse | JSONResponse:
    actor = audit.actor_from_auth(auth)

    async def failed(status: int, reason: str) -> None:
        await _record_failure(
            db, actor, _GENERATE, resource_id=str(data.item_id), status=status, reason=reason
        )

    try:
        result = await pipeline.generate_report(
            db, auth, actor=actor, item_id=data.item_id, environment=data.environment
        )
        # Before the commit: a report must not be saved and then fail to be returned.
        response = GenerateReportResponse(
            report_id=result.report_id, item_id=result.item_id, title=result.title
        )
        # The title is model output: the event names the report, never its text.
        audit.record(
            db,
            actor=actor,
            action=_GENERATE,
            resource_type="threat_intel",
            resource_id=result.report_id,
            summary={"item_id": str(result.item_id), "kev": result.kev_status},
        )
        await db.commit()
    except (ai_settings_service.AiSettingsServiceError, gateway.GatewayRejectionError) as exc:
        await failed(exc.status_code, exc.error.category.value)
        return _ai_error(exc.status_code, exc.error)
    except outbound.OutboundApprovalError as exc:
        await failed(403, exc.category)
        error = make_ai_error(AiErrorCategory(exc.category))
        if isinstance(exc, outbound.ResearchMarkedError):
            return JSONResponse(
                status_code=403,
                content={**error.model_dump(mode="json"), "reason": "research_marking"},
            )
        return _ai_error(403, error)
    except pipeline.ProviderFailureError as exc:
        await failed(502, exc.error.category.value)
        return _ai_error(502, exc.error)
    except pipeline.ThreatIntelError as exc:
        await failed(exc.status_code, exc.reason)
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except gateway.PreDispatchTimeoutError as exc:
        await failed(exc.status_code, gateway.PRE_DISPATCH_TIMEOUT)
        raise
    except HTTPException as exc:  # The ``initiated`` write failed: 503. Try once to record that.
        await failed(exc.status_code, "audit_unavailable")
        raise
    except Exception as exc:
        raise await _unexpected(db, actor, _GENERATE, str(data.item_id), exc) from None
    return response
