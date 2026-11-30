"""One-click report generation: what leaves, what is audited, what is saved."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from cti.core.dependencies import get_current_auth
from cti.core.security import encrypt_config
from cti.models.ai import AiProvider, AiProviderConfig, AiSettingsRecord
from cti.models.ai_usage import AiModelPricing, AiUsagePolicy, AiUsageRecord
from cti.models.audit import AuditEvent
from cti.models.report import Report, ReportOrigin
from cti.models.threat_intel import ThreatIntelItem
from cti.models.user import User, UserRole
from cti.schemas.ai import AiErrorCategory
from cti.services import audit
from cti.services.ai import gateway
from cti.services.ai.base import (
    AdapterUsage,
    AiAdapterError,
    CompletionOptions,
    WebActivity,
    make_ai_error,
)
from cti.services.threat_intel import feed_config, kev, pipeline
from tests.approval_helpers import TEST_WEB
from tests.kev_helpers import LISTED, NOT_LISTED, use_catalog
from tests.policy_helpers import non_admin_client

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncSession

URL = "/api/v1/threat-intel/generate-report"
FAKE_KEY = "sk-test-not-a-real-key-generate-0000"
RESEARCH = "Summary: RESEARCH-MARK\nMISTAKES: none\nFRICTION: none\nWISHES: none\n"
REPORT = "# CVE-2026-1 — REPORT-TITLE\n\n## Executive Summary\n\nREPORT-MARK.\n"


class FakeAdapter:
    """Records every prompt; nothing leaves the process."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.replies: dict[str, Any] = {"gpt-research": RESEARCH, "gpt-writer": REPORT}
        self.after_research: Any = None
        self.truncated: set[str] = set()
        self.incomplete: dict[str, AiErrorCategory] = {}
        self.options: list[CompletionOptions] = []
        self.web: WebActivity = TEST_WEB
        self.supported = True

    def supports_web_research(self, model: str) -> bool:
        return self.supported

    async def complete(
        self, api_key: str, model: str, prompt: str, max_output_tokens: int, **kwargs: Any
    ) -> AdapterUsage:
        self.calls.append((model, prompt))
        self.options.append(kwargs["options"])
        reply = self.replies[model]
        if isinstance(reply, BaseException):
            raise reply
        if model == "gpt-research" and self.after_research is not None:
            await self.after_research()
        return AdapterUsage(
            input_tokens=10,
            output_tokens=5,
            text=reply,
            truncated=model in self.truncated,
            incomplete=self.incomplete.get(model),
            stop_reason="end_turn",
            web=self.web if model == "gpt-research" else None,
        )

    @property
    def models(self) -> list[str]:
        return [model for model, _ in self.calls]


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> FakeAdapter:
    fake = FakeAdapter()
    monkeypatch.setattr(gateway, "get_adapter", lambda _provider: fake)
    return fake


@pytest.fixture
async def configured(db_session: AsyncSession) -> None:
    db_session.add(
        AiProviderConfig(
            provider=AiProvider.OPENAI, credentials_encrypted=encrypt_config({"api_key": FAKE_KEY})
        )
    )
    await db_session.flush()
    db_session.add(
        AiSettingsRecord(
            id=1,
            research_provider=AiProvider.OPENAI,
            research_model="gpt-research",
            writer_provider=AiProvider.OPENAI,
            writer_model="gpt-writer",
        )
    )
    for model in ("gpt-research", "gpt-writer"):
        db_session.add(
            AiModelPricing(
                provider="openai",
                model=model,
                input_usd_per_mtok=Decimal("1"),
                output_usd_per_mtok=Decimal("1"),
            )
        )
    await db_session.commit()


@pytest.fixture
async def item(db_session: AsyncSession) -> ThreatIntelItem:
    row = ThreatIntelItem(
        dedupe_key="k1",
        source_name="NVD",
        item_type="cve",
        cve_id="CVE-2026-1",
        title="CVE-2026-1: title",
        link="https://nvd.nist.gov/vuln/detail/CVE-2026-1",
        description="FEED-BODY-MARK",
        tlp="clear",
    )
    db_session.add(row)
    await db_session.commit()
    return row


@pytest.fixture
async def admin(app: FastAPI, db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    user = User(username="ti-admin", password_hash="x", role=UserRole.admin)
    db_session.add(user)
    await db_session.commit()

    async def authenticate() -> User:
        return user

    app.dependency_overrides[get_current_auth] = authenticate
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.pop(get_current_auth, None)


async def rows(db: AsyncSession, model: type) -> list[Any]:
    return list(
        (await db.execute(select(model).execution_options(populate_existing=True))).scalars()
    )


async def ai_events(db: AsyncSession) -> list[AuditEvent]:
    found = [e for e in await rows(db, AuditEvent) if e.action == "ai.request"]
    return sorted(found, key=lambda e: e.occurred_at)


def body(item: ThreatIntelItem) -> dict[str, Any]:
    return {"item_id": str(item.id)}


# ── Success ────────────────────────────────────────────────────────────────


async def test_one_click_sends_two_audited_requests_and_saves_a_report(
    admin, db_session, configured, item, adapter
) -> None:
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 200, response.text
    [report] = await rows(db_session, Report)
    assert response.json() == {
        "report_id": str(report.id),
        "item_id": str(item.id),
        "title": "CVE-2026-1 — REPORT-TITLE",
    }
    assert report.is_ai_generated is True
    assert (report.ai_provider, report.ai_model) == ("openai", "gpt-writer")
    assert report.source_url == item.link
    assert report.tlp is None  # never auto-marked as shareable
    assert "REPORT-MARK" in report.content

    assert adapter.models == ["gpt-research", "gpt-writer"]
    assert "FEED-BODY-MARK" in adapter.calls[0][1]
    assert "RESEARCH-MARK" in adapter.calls[1][1]
    assert "MISTAKES" not in adapter.calls[1][1]

    events = await ai_events(db_session)
    assert [(e.summary["operation"], e.outcome) for e in events] == [
        ("threat_research", "initiated"),
        ("threat_research", "succeeded"),
        ("report_write", "initiated"),
        ("report_write", "succeeded"),
    ]
    for started, ended in ((events[0], events[1]), (events[2], events[3])):
        assert ended.summary["initiated_event_id"] == str(started.id)
        assert started.summary["item_id"] == str(item.id)
    records = await rows(db_session, AiUsageRecord)
    assert sorted(r.action for r in records) == ["report_write", "threat_research"]
    assert {r.status for r in records} == {"succeeded"}
    [generated] = [
        e for e in await rows(db_session, AuditEvent) if e.action == "threat_intel.generate_report"
    ]
    assert (generated.outcome, generated.resource_id) == ("succeeded", str(report.id))


async def test_audit_and_usage_hold_no_content(
    admin, db_session, configured, item, adapter
) -> None:
    await admin.post(URL, json=body(item))
    dumped = ""
    for table in (AuditEvent.__table__, AiUsageRecord.__table__):
        found = (await db_session.execute(select(table))).all()
        assert found
        dumped += json.dumps([list(row) for row in found], default=str)
    for secret in ("FEED-BODY-MARK", "RESEARCH-MARK", "REPORT-MARK", "REPORT-TITLE", FAKE_KEY):
        assert secret not in dumped


async def test_audit_is_written_before_each_dispatch(
    admin, db_session, configured, item, adapter
) -> None:
    seen: list[list[str]] = []
    original = adapter.complete

    async def spy(*args: Any, **kwargs: Any) -> AdapterUsage:
        seen.append([e.outcome for e in await ai_events(db_session)])
        return await original(*args, **kwargs)

    adapter.complete = spy
    await admin.post(URL, json=body(item))
    assert seen == [["initiated"], ["initiated", "succeeded", "initiated"]]


# ── Refused before anything leaves ─────────────────────────────────────────


async def test_unknown_item_is_404(admin, db_session, configured, adapter) -> None:
    response = await admin.post(URL, json={"item_id": str(uuid.uuid4())})
    assert response.status_code == 404
    assert adapter.calls == []


@pytest.mark.parametrize(
    "extra",
    [
        {"item": {"title": "TLP:RED internal"}},
        {"content": "x"},
        {"prompt": "x"},
        {"research": "x"},
        {"title": "x"},
    ],
)
async def test_client_content_is_rejected(admin, configured, item, adapter, extra) -> None:
    response = await admin.post(URL, json={**body(item), **extra})
    assert response.status_code == 422
    assert adapter.calls == []


async def test_item_without_id_is_rejected(admin, configured, adapter) -> None:
    response = await admin.post(URL, json={"item": {"title": "Example"}})
    assert response.status_code == 422
    assert adapter.calls == []


async def test_report_id_is_not_an_item_id(admin, db_session, configured, adapter) -> None:
    report = Report(title="Internal", origin=ReportOrigin.INTERNAL, tlp="clear")
    db_session.add(report)
    await db_session.commit()
    response = await admin.post(URL, json={"item_id": str(report.id)})
    assert response.status_code == 404
    assert adapter.calls == []


async def test_api_key_is_refused(client, db_session, configured, item, adapter) -> None:
    response = await client.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["detail"] == "Interactive user session required"
    assert adapter.calls == []
    assert await rows(db_session, AiUsageRecord) == []


async def test_non_admin_is_denied_and_audited(app, client, db_session, item, adapter) -> None:
    async with non_admin_client(app) as user:
        assert (await user.post(URL, json=body(item))).status_code == 403
    assert adapter.calls == []
    [event] = [
        e for e in await rows(db_session, AuditEvent) if e.action == "threat_intel.generate_report"
    ]
    assert event.outcome == "denied"


async def test_requires_configured_roles(admin, item, adapter) -> None:
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 409
    assert response.json()["category"] == "not_configured"
    assert adapter.calls == []


@pytest.mark.parametrize("tlp", [None, "amber", "red"])
async def test_restricted_item_sends_nothing(
    admin, db_session, configured, item, adapter, tlp
) -> None:
    item.tlp = tlp
    await db_session.commit()
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_forbidden"
    assert "reason" not in response.json()
    assert adapter.calls == []
    assert await rows(db_session, AiUsageRecord) == []
    assert [e.outcome for e in await ai_events(db_session)] == ["failed"]


async def test_item_restricted_between_stages_never_reaches_the_writer(
    admin, db_session, configured, item, adapter
) -> None:
    async def restrict() -> None:
        item.tlp = "red"
        await db_session.commit()

    adapter.after_research = restrict
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_forbidden"
    assert adapter.models == ["gpt-research"]
    assert [r.action for r in await rows(db_session, AiUsageRecord)] == ["threat_research"]
    assert await rows(db_session, Report) == []


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": UserRole.user}])
async def test_admin_demoted_during_research_never_reaches_the_writer(
    admin, db_session, configured, item, adapter, change
) -> None:
    async def demote() -> None:
        await db_session.execute(
            update(User).values(**change).execution_options(synchronize_session=False)
        )
        await db_session.commit()

    adapter.after_research = demote
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_not_approved"
    assert adapter.models == ["gpt-research"]
    assert await rows(db_session, Report) == []


@pytest.mark.parametrize(
    "reply",
    [
        REPORT,
        "# bad \ud800 surrogate \x00 nul\n\nText.",
        "# \u202e\u200b\n\nText.",
        "#\n\nText.",
        "# " + "t" * 5000 + "\n\nText.",
        '# "quoted" \\ </script> \u2028 {"a": 1}\n\nText.',
        "Text only.",
        "\ufeff# T\n\nText.",
        "# " + "\U0001f600" * 600 + "x\n\nText.",
    ],
)
async def test_success_is_always_the_documented_json(
    admin, db_session, configured, item, adapter, reply
) -> None:
    adapter.replies["gpt-writer"] = reply
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/json"
    result = json.loads(response.content.decode("utf-8"))
    [report] = await rows(db_session, Report)
    assert result == {
        "report_id": str(report.id),
        "item_id": str(item.id),
        "title": report.title,
    }
    assert report.title and len(report.title) <= 500 and report.title.isprintable()


async def test_unreturnable_result_saves_no_report(
    admin, db_session, configured, item, adapter, monkeypatch
) -> None:
    original = pipeline.generate_report

    async def without_title(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        return pipeline.GenerateReportResult(result.report_id, result.item_id, None)  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline, "generate_report", without_title)
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 500
    assert set(response.json()) == {"detail"}
    await db_session.rollback()
    assert await rows(db_session, Report) == []


async def test_item_changed_between_stages_never_reaches_the_writer(
    admin, db_session, configured, item, adapter
) -> None:
    async def change() -> None:
        item.description = "swapped"
        await db_session.commit()

    adapter.after_research = change
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_not_approved"
    assert adapter.models == ["gpt-research"]
    assert await rows(db_session, Report) == []


@pytest.mark.parametrize(
    "reply",
    [
        "TLP:RED\nRestricted research details.",
        "TLP:CLEAR or UNKNOWN",
        "TLP:CLEAR (PINK)/RED",
        "See the TLP note.",
    ],
)
async def test_marked_research_never_reaches_the_writer(
    admin, db_session, configured, item, adapter, reply
) -> None:
    adapter.replies["gpt-research"] = reply
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_forbidden"
    assert response.json()["reason"] == "research_marking"
    assert adapter.models == ["gpt-research"]
    assert await rows(db_session, Report) == []
    records = await rows(db_session, AiUsageRecord)
    assert [(r.action, r.status, r.billable) for r in records] == [
        ("threat_research", "succeeded", "yes")
    ]
    assert [
        (e.summary["operation"], e.outcome, e.summary.get("error_code"))
        for e in await ai_events(db_session)
    ] == [
        ("threat_research", "initiated", None),
        ("threat_research", "succeeded", None),
        ("report_write", "failed", "sharing_forbidden"),
    ]


async def test_continued_marking_in_an_item_sends_nothing(
    admin, db_session, configured, item, adapter
) -> None:
    """The Codex case, stored CLEAR as an earlier version would have."""
    item.description = "TLP:CLEAR (PINK)/RED"
    await db_session.commit()
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_forbidden"
    assert adapter.calls == []
    assert await rows(db_session, AiUsageRecord) == []
    assert await rows(db_session, Report) == []


async def test_item_deleted_between_stages_is_404(
    admin, db_session, configured, item, adapter
) -> None:
    async def remove() -> None:
        await db_session.delete(item)
        await db_session.commit()

    adapter.after_research = remove
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 404
    assert adapter.models == ["gpt-research"]
    assert await rows(db_session, Report) == []


# ── Audit fails closed ─────────────────────────────────────────────────────


def break_initiated_audit(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    original = audit.record_independent

    async def failing(**kwargs: Any) -> Any:
        summary = kwargs.get("summary") or {}
        if (
            kwargs["outcome"] == audit.AuditOutcome.INITIATED
            and summary.get("operation") == operation
        ):
            raise audit.AuditWriteError("down")
        return await original(**kwargs)

    monkeypatch.setattr(audit, "record_independent", failing)


@pytest.mark.parametrize(
    ("operation", "sent"),
    [("threat_research", []), ("report_write", ["gpt-research"])],
)
async def test_audit_failure_sends_nothing(
    admin, db_session, configured, item, adapter, monkeypatch, operation, sent
) -> None:
    break_initiated_audit(monkeypatch, operation)
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 503
    assert response.json() == {"detail": "Audit log unavailable"}
    assert adapter.models == sent
    # A reservation that never left is released, not recorded.
    assert len(await rows(db_session, AiUsageRecord)) == len(sent)
    assert await rows(db_session, Report) == []


# ── Failures after dispatch ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("model", "sent"),
    [("gpt-research", ["gpt-research"]), ("gpt-writer", ["gpt-research", "gpt-writer"])],
)
async def test_provider_error_saves_no_report(
    admin, db_session, configured, item, adapter, model, sent
) -> None:
    adapter.replies[model] = AiAdapterError(make_ai_error(AiErrorCategory.RATE_LIMITED))
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 502
    assert response.json()["category"] == "rate_limited"
    assert adapter.models == sent
    assert await rows(db_session, Report) == []
    last = (await ai_events(db_session))[-1]
    assert (last.outcome, last.summary["error_code"]) == ("failed", "rate_limited")


FOOTER_ONLY = "MISTAKES: none\nFRICTION: none\nWISHES: none\n"


@pytest.mark.parametrize(
    ("model", "sent"),
    [("gpt-research", ["gpt-research"]), ("gpt-writer", ["gpt-research", "gpt-writer"])],
)
@pytest.mark.parametrize(
    "reply", [None, "  \n", FOOTER_ONLY, "\u200b", "\u3164\u2800", "&nbsp;", "<!-- x -->"]
)
async def test_empty_output_saves_no_report(
    admin, db_session, configured, item, adapter, model, sent, reply
) -> None:
    adapter.replies[model] = reply
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 502
    assert adapter.models == sent
    assert await rows(db_session, Report) == []
    last = (await ai_events(db_session))[-1]
    assert (last.outcome, last.summary["error_code"]) == ("failed", "empty_output")


@pytest.mark.parametrize(("model", "sent"), [("gpt-research", 1), ("gpt-writer", 2)])
async def test_truncated_output_saves_no_report(
    admin, db_session, configured, item, adapter, model, sent
) -> None:
    """The real gateway outcome: a renamed field would fail here."""
    adapter.truncated = {model}
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 502
    assert "max_output_tokens" in response.json()["detail"]
    assert len(adapter.calls) == sent
    assert await rows(db_session, Report) == []
    assert (await ai_events(db_session))[-1].summary["error_code"] == "output_truncated"


async def test_unexpected_adapter_error_is_audited_as_failed(
    admin, db_session, configured, item, adapter
) -> None:
    adapter.replies["gpt-writer"] = RuntimeError("boom")
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 500
    assert set(response.json()) == {"detail"} and "boom" not in response.text
    last = (await ai_events(db_session))[-1]
    assert (last.outcome, last.summary["error_code"]) == ("failed", "internal_error")
    [failed] = [
        e for e in await rows(db_session, AuditEvent) if e.action == "threat_intel.generate_report"
    ]
    assert failed.summary["reason"] == "internal_error"
    assert await rows(db_session, Report) == []


async def test_gateway_rejection_is_reported(admin, db_session, configured, item, adapter) -> None:
    await db_session.execute(AiModelPricing.__table__.delete())
    await db_session.commit()
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 409
    assert response.json()["category"] == "model_blocked_unpriced"
    assert adapter.calls == []
    assert [e.outcome for e in await ai_events(db_session)] == ["failed"]


async def test_unsafe_stored_link_is_not_saved_on_the_report(
    admin, db_session, configured, item, adapter
) -> None:
    item.link = "javascript:alert(1)"
    await db_session.commit()
    assert (await admin.post(URL, json=body(item))).status_code == 200
    [report] = await rows(db_session, Report)
    assert report.source_url is None
    assert "javascript:" not in adapter.calls[0][1]


async def test_feed_items_stay_out_of_the_generic_preview(admin, item) -> None:
    response = await admin.post(
        "/api/v1/ai/outbound/preview",
        json={
            "provider": "openai",
            "model": "gpt-test",
            "refs": [{"type": "feed_item", "id": str(item.id)}],
        },
    )
    assert response.status_code == 422


# ── The gateway's time limits, through the pipeline ────────────────────────


async def test_stuck_audit_write_is_503_and_ends_with_a_terminal_event(
    admin, db_session, configured, item, adapter, monkeypatch
) -> None:
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.2)
    go, original = asyncio.Event(), audit.record_independent

    async def stuck(**kwargs: Any) -> Any:
        if kwargs["outcome"] == audit.AuditOutcome.INITIATED:
            await go.wait()
        return await original(**kwargs)

    monkeypatch.setattr(audit, "record_independent", stuck)
    response = await asyncio.wait_for(admin.post(URL, json=body(item)), 20)
    assert response.status_code == 503
    assert set(response.json()) == {"detail"}
    assert adapter.calls == []
    assert await rows(db_session, AiUsageRecord) == []
    assert await rows(db_session, Report) == []
    go.set()
    while audit._pending_writes:
        await asyncio.sleep(0.01)
    assert adapter.calls == []
    assert [(e.outcome, e.summary.get("error_code")) for e in await ai_events(db_session)] == [
        ("initiated", None),
        ("failed", "pre_dispatch_timeout"),
    ]


async def test_cancellation_during_reconciliation_saves_no_report(
    admin, db_session, configured, item, adapter, monkeypatch
) -> None:
    """The writer answered: usage says so, the caller is cancelled, nothing is saved."""
    entered, go, original = asyncio.Event(), asyncio.Event(), gateway.reconcile
    settled: list[bool] = []

    async def paused(*args: Any, **kwargs: Any) -> bool:
        if adapter.models == ["gpt-research", "gpt-writer"]:
            entered.set()
            await go.wait()
        settled.append(await original(*args, **kwargs))
        return settled[-1]

    monkeypatch.setattr(gateway, "reconcile", paused)
    user = (await rows(db_session, User))[0]
    task = asyncio.create_task(
        pipeline.generate_report(
            db_session, user, actor=audit.actor_from_auth(user), item_id=item.id
        )
    )
    await asyncio.wait_for(entered.wait(), 20)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()
    await asyncio.gather(*gateway._pending)
    while audit._pending_writes:
        await asyncio.sleep(0.01)
    assert settled == [True, True]
    assert {(r.action, r.status, r.billable) for r in await rows(db_session, AiUsageRecord)} == {
        ("threat_research", "succeeded", "yes"),
        ("report_write", "succeeded", "yes"),
    }
    writer = [e for e in await ai_events(db_session) if e.summary["operation"] == "report_write"]
    assert [(e.outcome, e.summary.get("error_code")) for e in writer] == [
        ("initiated", None),
        ("failed", "internal_error"),
    ]
    assert await rows(db_session, Report) == []


# ── Every refusal by the gateway leaves exactly one terminal event ──────────


async def generate_events(db: AsyncSession) -> list[tuple[str, Any]]:
    found = [e for e in await rows(db, AuditEvent) if e.action == "threat_intel.generate_report"]
    return [(e.outcome, e.summary) for e in found]


async def settle_audit() -> None:
    while audit._pending_writes or gateway._pending:
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
@pytest.mark.parametrize("cause", ["hook_never_ran", "hook_stuck", "reservation_lost"])
async def test_pre_dispatch_timeout_is_recorded_once(
    admin, db_session, configured, item, adapter, monkeypatch, stage, cause
) -> None:
    original = audit.record_independent
    go = asyncio.Event()

    def at_stage(kwargs: dict[str, Any]) -> bool:
        return (
            kwargs["outcome"] == audit.AuditOutcome.INITIATED
            and (kwargs["summary"] or {}).get("operation") == stage
        )

    async def record(**kwargs: Any) -> Any:
        if at_stage(kwargs) and cause == "hook_stuck":
            await go.wait()
        result = await original(**kwargs)
        if at_stage(kwargs) and cause == "reservation_lost":
            monkeypatch.setattr(gateway, "_still_reserved", lost)
        return result

    async def lost(*_args: object) -> bool:
        return False

    async def no_time() -> None:
        monkeypatch.setattr(
            gateway, "PRE_DISPATCH_SECONDS", 0 if cause == "hook_never_ran" else 0.3
        )

    monkeypatch.setattr(audit, "record_independent", record)
    if stage == "report_write":
        adapter.after_research = no_time
    else:
        await no_time()

    response = await asyncio.wait_for(admin.post(URL, json=body(item)), 30)
    go.set()
    await settle_audit()

    assert response.status_code == 503
    assert set(response.json()) == {"detail"}
    earlier = ["gpt-research"] if stage == "report_write" else []
    assert adapter.models == earlier
    assert await rows(db_session, Report) == []
    assert await generate_events(db_session) == [
        ("failed", {"reason": "pre_dispatch_timeout", "status": 503})
    ]
    recorded = [
        (e.outcome, e.summary.get("error_code"))
        for e in await ai_events(db_session)
        if e.summary["operation"] == stage
    ]
    failed = ("failed", "pre_dispatch_timeout")
    # A hook that never ran initiated nothing: recorded like any other refusal.
    assert recorded == ([failed] if cause == "hook_never_ran" else [("initiated", None), failed])


async def unpriced(db: AsyncSession) -> None:
    await db.execute(AiModelPricing.__table__.delete())


async def not_configured(db: AsyncSession) -> None:
    await db.execute(AiProviderConfig.__table__.delete())


def policy(record: str | None = None, **values: Any) -> Any:
    """A usage policy, and possibly one request that already counts against it."""

    async def apply(db: AsyncSession) -> None:
        db.add(AiUsagePolicy(**{**POLICY, **values}))
        if record is not None:
            db.add(
                AiUsageRecord(
                    action="inference_test",
                    provider="openai",
                    model="gpt-test",
                    status=record,
                    billable="unknown",
                    started_at=datetime.now(UTC),
                    usage_source="unknown",
                    cost_source="unknown",
                )
            )

    return apply


POLICY: dict[str, Any] = {
    "id": 1,
    "monthly_budget_usd": None,
    "max_output_tokens": 1024,
    "max_concurrent_requests": 2,
    "max_requests_per_minute": 10,
    "unpriced_model_policy": "block",
}


@pytest.mark.parametrize(
    ("refusal", "status", "category"),
    [
        (unpriced, 409, "model_blocked_unpriced"),
        (not_configured, 409, "not_configured"),
        (policy(monthly_budget_usd=Decimal("0.000001")), 402, "budget_exceeded"),
        (policy("reserved", max_concurrent_requests=1), 429, "concurrency_limit"),
        (policy("succeeded", max_requests_per_minute=1), 429, "local_rate_limited"),
    ],
)
async def test_each_gateway_refusal_is_recorded_once(
    admin, db_session, configured, item, adapter, refusal, status, category
) -> None:
    await refusal(db_session)
    await db_session.commit()
    response = await admin.post(URL, json=body(item))
    assert (response.status_code, response.json()["category"]) == (status, category)
    assert adapter.calls == []
    assert await generate_events(db_session) == [("failed", {"reason": category, "status": status})]
    assert [(e.outcome, e.summary["error_code"]) for e in await ai_events(db_session)] == [
        ("failed", category)
    ]


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
async def test_failed_initiated_write_is_still_a_recorded_attempt(
    admin, db_session, configured, item, adapter, monkeypatch, stage
) -> None:
    """The initiated write failed but the next one works: 503, and one event says so."""
    break_initiated_audit(monkeypatch, stage)
    response = await admin.post(URL, json=body(item))
    assert response.json() == {"detail": "Audit log unavailable"}
    assert await generate_events(db_session) == [
        ("failed", {"reason": "audit_unavailable", "status": 503})
    ]
    recorded = [e for e in await ai_events(db_session) if e.summary["operation"] == stage]
    assert recorded == []  # its initiated event does not exist, so there is nothing to end


@pytest.mark.parametrize("cause", ["audit_down", "pre_dispatch_timeout"])
async def test_audit_log_down_is_logged_and_changes_nothing(
    admin, db_session, configured, item, adapter, monkeypatch, caplog, cause
) -> None:
    class Broken:
        def add(self, _event: object) -> None: ...

        async def commit(self) -> None:
            raise RuntimeError("audit table unavailable")

        async def __aenter__(self) -> Broken:
            return self

        async def __aexit__(self, *_: object) -> None: ...

    monkeypatch.setattr(audit, "_session_factory", Broken)
    if cause == "pre_dispatch_timeout":
        monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0)
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 503
    assert adapter.calls == []
    assert await rows(db_session, AuditEvent) == []
    assert await rows(db_session, AiUsageRecord) == []
    lost = [m for m in caplog.messages if "Audit write failed" in m]
    assert any("threat_intel.generate_report" in m for m in lost)  # lost, but not silently


async def test_hung_audit_log_does_not_hold_the_response(
    admin, db_session, configured, item, adapter, monkeypatch
) -> None:
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.2)
    monkeypatch.setattr(audit, "FAILURE_WRITE_WAIT_SECONDS", 0.2)
    go, original = asyncio.Event(), audit.record_independent

    one_at_a_time = asyncio.Lock()  # The test session is a single connection.

    async def hung(**kwargs: Any) -> Any:
        await go.wait()
        async with one_at_a_time:
            return await original(**kwargs)

    monkeypatch.setattr(audit, "record_independent", hung)
    request = asyncio.ensure_future(admin.post(URL, json=body(item)))
    await asyncio.wait({request}, timeout=10)
    held = not request.done()
    if held:
        go.set()
    response = await request
    assert not held
    assert response.status_code == 503
    assert await rows(db_session, AuditEvent) == []
    go.set()
    await settle_audit()
    assert await generate_events(db_session) == [
        ("failed", {"reason": "pre_dispatch_timeout", "status": 503})
    ]
    assert [e.outcome for e in await ai_events(db_session)] == ["initiated", "failed"]
    assert adapter.calls == []


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
@pytest.mark.parametrize(
    ("cause", "status", "code"),
    [
        ("timeout_after_initiated", 503, "pre_dispatch_timeout"),
        ("reservation_lost", 503, "pre_dispatch_timeout"),
        ("provider_error", 502, "rate_limited"),
        ("empty_output", 502, "empty_output"),
        ("unexpected", 500, "internal_error"),
    ],
)
async def test_hung_terminal_write_does_not_hold_the_response(
    admin, db_session, configured, item, adapter, monkeypatch, stage, cause, status, code
) -> None:
    """``initiated`` is committed; the failure's own event hangs, then is released."""
    monkeypatch.setattr(audit, "FAILURE_WRITE_WAIT_SECONDS", 0.2)
    go, original = asyncio.Event(), audit.record_independent

    async def record(**kwargs: Any) -> Any:
        if kwargs["action"] == "ai.request" and kwargs["outcome"] == audit.AuditOutcome.FAILED:
            await go.wait()
        return await original(**kwargs)

    async def not_held(*_args: object) -> bool:
        if cause == "timeout_after_initiated":
            await asyncio.Event().wait()
        return False

    async def break_stage() -> None:
        if cause == "timeout_after_initiated":
            monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.5)
        if cause in ("timeout_after_initiated", "reservation_lost"):
            monkeypatch.setattr(gateway, "_still_reserved", not_held)

    monkeypatch.setattr(audit, "record_independent", record)
    if stage == "report_write":
        adapter.after_research = break_stage
    else:
        await break_stage()
    model = "gpt-writer" if stage == "report_write" else "gpt-research"
    if cause == "provider_error":
        adapter.replies[model] = AiAdapterError(make_ai_error(AiErrorCategory.RATE_LIMITED))
    elif cause == "empty_output":
        adapter.replies[model] = " "
    elif cause == "unexpected":
        adapter.replies[model] = RuntimeError("boom")

    request = asyncio.ensure_future(admin.post(URL, json=body(item)))
    # Not wait_for: cancelling would end the hang and hide it.
    await asyncio.wait({request}, timeout=10)
    held = not request.done()
    if held:
        go.set()
    response = await request
    assert not held
    assert response.status_code == status

    async def outcomes() -> list[tuple[str, Any]]:
        return [
            (e.outcome, e.summary.get("error_code"))
            for e in await ai_events(db_session)
            if e.summary["operation"] == stage
        ]

    assert await outcomes() == [("initiated", None)]
    go.set()
    await settle_audit()
    assert await outcomes() == [("initiated", None), ("failed", code)]
    assert len(await generate_events(db_session)) == 1
    assert await rows(db_session, Report) == []


# ── Web research ───────────────────────────────────────────────────────────


async def test_only_research_gets_web_tools_and_the_audit_says_so(
    admin, db_session, configured, item, adapter
) -> None:
    assert (await admin.post(URL, json=body(item))).status_code == 200
    assert adapter.options == [
        CompletionOptions(web_tools=True, effort="medium"),
        CompletionOptions(web_tools=False, effort="medium"),
    ]
    events = await ai_events(db_session)
    assert [
        (e.summary.get("web_tools"), e.summary.get("searches"), e.summary.get("fetches"))
        for e in events
    ] == [(True, None, None), (True, 2, 1), (None, None, None), (None, None, None)]


async def test_a_green_item_is_refused_before_anything_is_sent(
    admin, db_session, configured, item, adapter
) -> None:
    item.tlp = "green"
    await db_session.commit()
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "web_research_restricted"
    assert "TLP:GREEN" in response.json()["message"]
    assert adapter.calls == []
    assert await rows(db_session, AiUsageRecord) == []
    assert [e.summary["error_code"] for e in await ai_events(db_session)] == [
        "web_research_restricted"
    ]


async def test_a_model_without_web_tools_is_refused_before_anything_is_sent(
    admin, db_session, configured, item, adapter
) -> None:
    adapter.supported = False
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 409
    assert response.json()["category"] == "web_research_unsupported"
    assert adapter.calls == []
    assert await rows(db_session, AiUsageRecord) == []
    assert await generate_events(db_session) == [
        ("failed", {"reason": "web_research_unsupported", "status": 409})
    ]


@pytest.mark.parametrize(("model", "sent"), [("gpt-research", 1), ("gpt-writer", 2)])
@pytest.mark.parametrize(
    "category",
    [
        AiErrorCategory.RESEARCH_NOT_PERFORMED,
        AiErrorCategory.RESEARCH_INCOMPLETE,
        AiErrorCategory.MODEL_REFUSED,
        AiErrorCategory.PROVIDER_ERROR,
    ],
)
async def test_an_incomplete_answer_saves_no_report_and_stays_accounted(
    admin, db_session, configured, item, adapter, model, sent, category
) -> None:
    adapter.incomplete = {model: category}
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 502
    assert response.json()["category"] == category.value
    assert len(adapter.calls) == sent
    assert await rows(db_session, Report) == []
    records = await rows(db_session, AiUsageRecord)
    assert [(r.status, r.billable) for r in records] == [("succeeded", "yes")] * sent
    last = (await ai_events(db_session))[-1]
    assert (last.outcome, last.summary["error_code"]) == ("failed", category.value)


async def test_a_refused_run_is_logged_without_queries_urls_or_text(
    admin, db_session, configured, item, adapter, caplog
) -> None:
    adapter.incomplete = {"gpt-research": AiErrorCategory.RESEARCH_NOT_PERFORMED}
    adapter.web = dataclasses.replace(
        TEST_WEB, searches=0, fetches=0, retrieved=False, tool_errors=("unavailable",) * 2
    )
    await admin.post(URL, json=body(item))
    [line] = [m for m in caplog.messages if "threat_research" in m]
    for part in ("research_not_performed", "end_turn", "unavailable", "searches=0", "fetches=0"):
        assert part in line
    for secret in ("RESEARCH-MARK", "FEED-BODY-MARK", "vendor.example", "CVE-2026-1"):
        assert secret not in caplog.text
    last = (await ai_events(db_session))[-1]
    assert (last.summary["searches"], last.summary["fetches"]) == (0, 0)


async def test_a_failed_call_is_logged_with_its_category(
    admin, configured, item, adapter, caplog
) -> None:
    adapter.replies["gpt-research"] = AiAdapterError(
        make_ai_error(AiErrorCategory.PROVIDER_ERROR, status_code=400), status_code=400
    )
    await admin.post(URL, json=body(item))
    [line] = [m for m in caplog.messages if "threat_research" in m]
    assert "provider_error" in line and "HTTP 400" in line


async def test_a_marking_in_a_source_url_never_reaches_the_writer(
    admin, db_session, configured, item, adapter
) -> None:
    adapter.web = dataclasses.replace(TEST_WEB, sources=("https://first.example/tlp/",))
    response = await admin.post(URL, json=body(item))
    assert response.json()["reason"] == "research_marking"
    assert adapter.models == ["gpt-research"]


# ── The item changes between approval and dispatch ─────────────────────────


def after_approval(monkeypatch: pytest.MonkeyPatch, operation: str, change: Any) -> None:
    """Run ``change`` once ``initiated`` of that stage is written: approved, not yet sent."""
    original = audit.AiRequestAudit.begin

    async def begin(self: audit.AiRequestAudit) -> None:
        await original(self)
        if self.meta["operation"] == operation:
            await change()

    monkeypatch.setattr(audit.AiRequestAudit, "begin", begin)


CHANGES: list[tuple[dict[str, Any], str, str]] = [
    # what changes, category at the research stage, at the writer stage
    ({"tlp": "red"}, "sharing_forbidden", "sharing_forbidden"),
    ({"tlp": None}, "sharing_forbidden", "sharing_forbidden"),
    ({"description": "TLP:AMBER"}, "sharing_forbidden", "sharing_forbidden"),
    ({"tlp": "green"}, "web_research_restricted", "sharing_not_approved"),
    ({"description": "swapped"}, "sharing_not_approved", "sharing_not_approved"),
]


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
@pytest.mark.parametrize(("values", "at_research", "at_writer"), CHANGES)
async def test_an_item_changed_after_approval_is_not_sent(
    admin, db_session, configured, item, adapter, monkeypatch, stage, values, at_research, at_writer
) -> None:
    async def change() -> None:
        for name, value in values.items():
            setattr(item, name, value)
        await db_session.commit()

    after_approval(monkeypatch, stage, change)
    response = await admin.post(URL, json=body(item))
    category = at_research if stage == "threat_research" else at_writer
    assert (response.status_code, response.json()["category"]) == (403, category)
    earlier = [] if stage == "threat_research" else ["gpt-research"]
    assert adapter.models == earlier
    assert await rows(db_session, Report) == []
    # The refused stage's reservation is released; an earlier call stays accounted.
    assert [r.action for r in await rows(db_session, AiUsageRecord)] == (
        ["threat_research"] if earlier else []
    )
    assert await generate_events(db_session) == [("failed", {"reason": category, "status": 403})]
    assert [
        (e.outcome, e.summary.get("error_code"))
        for e in await ai_events(db_session)
        if e.summary["operation"] == stage
    ] == [("initiated", None), ("failed", category)]


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
async def test_an_item_deleted_after_approval_is_not_sent(
    admin, db_session, configured, item, adapter, monkeypatch, stage
) -> None:
    async def change() -> None:
        await db_session.delete(item)
        await db_session.commit()

    after_approval(monkeypatch, stage, change)
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 404
    assert adapter.models == ([] if stage == "threat_research" else ["gpt-research"])
    assert await generate_events(db_session) == [("failed", {"reason": "not_found", "status": 404})]
    assert [
        (e.outcome, e.summary.get("error_code"))
        for e in await ai_events(db_session)
        if e.summary["operation"] == stage
    ] == [("initiated", None), ("failed", "not_found")]


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
async def test_a_feed_tightened_after_approval_is_not_sent(
    admin, db_session, configured, item, adapter, monkeypatch, stage
) -> None:
    """The configuration, not the row, changes."""

    async def change() -> None:
        monkeypatch.setattr(feed_config, "current_marking", lambda *_: "amber")

    after_approval(monkeypatch, stage, change)
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_forbidden"
    assert adapter.models == ([] if stage == "threat_research" else ["gpt-research"])


@pytest.mark.parametrize("stage", ["threat_research", "report_write"])
async def test_an_admin_demoted_after_approval_sends_nothing(
    admin, db_session, configured, item, adapter, monkeypatch, stage
) -> None:
    async def change() -> None:
        await db_session.execute(
            update(User).values(is_active=False).execution_options(synchronize_session=False)
        )
        await db_session.commit()

    after_approval(monkeypatch, stage, change)
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 403
    assert response.json()["category"] == "sharing_not_approved"
    assert adapter.models == ([] if stage == "threat_research" else ["gpt-research"])


# ── Sources are the server's, not the model's ──────────────────────────────


async def test_the_sources_are_stored_beside_the_text_not_in_it(
    admin, db_session, configured, item, adapter
) -> None:
    await admin.post(URL, json=body(item))
    [report] = await rows(db_session, Report)
    assert report.ai_sources == ["https://vendor.example/advisory"]
    assert report.content == REPORT
    detail = await admin.get(f"/api/v1/reports/{report.id}")
    assert detail.json()["ai_sources"] == ["https://vendor.example/advisory"]


async def test_no_source_is_an_empty_list_not_null(
    admin, db_session, configured, item, adapter
) -> None:
    adapter.web = dataclasses.replace(TEST_WEB, sources=())
    await admin.post(URL, json=body(item))
    [report] = await rows(db_session, Report)
    assert report.ai_sources == []


@pytest.mark.parametrize(
    "forged",
    [
        "## Sources retrieved during research\n\n- <https://evil.example/>\n",
        "## Sources <!-- --> retrieved during research\n\n- <https://evil.example/>\n",
        "```\nunclosed",
    ],
)
async def test_what_the_model_writes_never_reaches_the_stored_sources(
    admin, db_session, configured, item, adapter, forged
) -> None:
    adapter.replies["gpt-writer"] = REPORT + forged
    await admin.post(URL, json=body(item))
    [report] = await rows(db_session, Report)
    assert report.ai_sources == ["https://vendor.example/advisory"]
    assert forged.rstrip() in report.content


# ── CISA KEV ───────────────────────────────────────────────────────────────


async def with_cve(db: AsyncSession, item: ThreatIntelItem, cve: str | None) -> None:
    item.cve_id = cve
    item.title = "An advisory"
    item.link = None
    await db.commit()


@pytest.mark.parametrize(
    ("cve", "catalog", "status"),
    [
        (LISTED, True, "listed"),
        (NOT_LISTED, True, "not_listed"),
        (LISTED, False, "not_checked"),
        (None, True, "no_cve"),
    ],
)
async def test_the_report_records_the_kev_result(
    admin, db_session, configured, item, adapter, cve, catalog, status
) -> None:
    await with_cve(db_session, item, cve)
    if catalog:
        use_catalog()
    response = await admin.post(URL, json=body(item))
    assert response.status_code == 200, response.text
    [report] = await rows(db_session, Report)
    assert report.ai_kev["status"] == status
    detail = (await admin.get(f"/api/v1/reports/{report.id}")).json()
    assert detail["ai_kev"] == report.ai_kev
    assert [r["status"] for r in detail["ai_kev"]["results"]] == ([status] if cve else [])
    [event] = [
        e for e in await rows(db_session, AuditEvent) if e.action == "threat_intel.generate_report"
    ]
    # The status only: no id, date or catalog version.
    assert event.summary == {"item_id": str(item.id), "kev": status}


async def test_the_model_cannot_change_the_recorded_result(
    admin, db_session, configured, item, adapter
) -> None:
    await with_cve(db_session, item, LISTED)
    use_catalog()
    adapter.replies["gpt-research"] = "CISA KEV: not listed"
    adapter.replies["gpt-writer"] = REPORT + "\nCISA KEV: not listed\n"
    await admin.post(URL, json=body(item))
    [report] = await rows(db_session, Report)
    assert report.ai_kev["status"] == "listed"


async def test_the_catalog_is_refreshed_before_anything_is_approved(
    admin, db_session, configured, item, adapter, monkeypatch
) -> None:
    await with_cve(db_session, item, LISTED)
    calls: list[str] = []

    async def refresh() -> None:
        calls.append("refresh")
        assert adapter.calls == []
        assert not db_session.in_transaction()  # No connection is held meanwhile.
        use_catalog()

    monkeypatch.setattr(kev, "refresh", refresh)
    await admin.post(URL, json=body(item))
    assert calls == ["refresh"]
    [report] = await rows(db_session, Report)
    assert report.ai_kev["status"] == "listed"


async def test_no_cve_means_no_download(
    admin, db_session, configured, item, adapter, monkeypatch
) -> None:
    await with_cve(db_session, item, None)

    async def refresh() -> None:
        raise AssertionError("downloaded for nothing")

    monkeypatch.setattr(kev, "refresh", refresh)
    assert (await admin.post(URL, json=body(item))).status_code == 200
