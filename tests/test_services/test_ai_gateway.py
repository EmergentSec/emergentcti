"""AI usage gateway: admission, accounting and reconciliation (#17).

Provider HTTP is mocked with pytest-httpx or replaced by an in-process fake
adapter; nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, update

from cti.core.security import encrypt_config
from cti.models.ai import AiProvider, AiProviderConfig
from cti.models.ai_usage import AiAction, AiModelPricing, AiUsagePolicy, AiUsageRecord
from cti.models.audit import ActorType
from cti.schemas.ai import AiErrorCategory
from cti.services.ai import gateway
from cti.services.ai.base import (
    COMPLETION_TIMEOUT_SECONDS,
    INFERENCE_PROMPT,
    AdapterUsage,
    AiAdapterError,
    make_ai_error,
)
from cti.services.ai.openai import OpenAiAdapter
from cti.services.audit import Actor
from tests.approval_helpers import mint_test_approval

if TYPE_CHECKING:
    from pytest_httpx import HTTPXMock
    from sqlalchemy.ext.asyncio import AsyncSession

    from cti.services.ai.outbound_types import ApprovedOutbound

FAKE_KEY = "sk-test-gateway-not-a-real-key-7777"
SENTINEL = "RESPONSE-SENTINEL-feedface"
CHAT_URL = "https://api.openai.com/v1/chat/completions"
ACTOR = Actor(ActorType.USER, None, "analyst-one")
# 30-byte prompt + 64 overhead = 94 input tokens; 1024 output tokens.
# At $1000/Mtok in and out the reservation is (94 + 1024) * 1000 / 1e6.
EXPENSIVE = Decimal("1000")
EXPENSIVE_RESERVATION = Decimal("1.118000")
NOW = datetime(2026, 11, 15, 12, 0, 0, tzinfo=UTC)


# ── fixtures and helpers ───────────────────────────────────────────────────


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The gateway's clock: set ``clock[0]`` to move time."""
    moment = [NOW]
    monkeypatch.setattr(gateway, "_now", lambda: moment[0])
    return moment


@pytest.fixture
async def configured(db_session: AsyncSession) -> None:
    db_session.add(
        AiProviderConfig(
            provider=AiProvider.OPENAI,
            credentials_encrypted=encrypt_config({"api_key": FAKE_KEY}),
        )
    )
    await db_session.commit()


async def set_policy(db: AsyncSession, **values: Any) -> None:
    policy = await db.get(AiUsagePolicy, 1)
    if policy is None:
        policy = gateway.default_policy()
        db.add(policy)
    for name, value in values.items():
        setattr(policy, name, value)
    await db.commit()


async def set_price(
    db: AsyncSession,
    model: str = "gpt-test",
    input_price: Decimal = Decimal("1"),
    output_price: Decimal = Decimal("2"),
) -> None:
    db.add(
        AiModelPricing(
            provider="openai",
            model=model,
            input_usd_per_mtok=input_price,
            output_usd_per_mtok=output_price,
        )
    )
    await db.commit()


async def records(db: AsyncSession) -> list[Any]:
    """Rows straight from the table, bypassing the identity map."""
    result = await db.execute(
        select(AiUsageRecord.__table__).order_by(AiUsageRecord.started_at, AiUsageRecord.id)
    )
    return list(result.all())


async def add_record(db: AsyncSession, **values: Any) -> AiUsageRecord:
    row: dict[str, Any] = {
        "action": "inference_test",
        "provider": "openai",
        "model": "gpt-test",
        "status": "succeeded",
        "billable": "yes",
        "started_at": NOW,
        "usage_source": "unknown",
        "cost_source": "unknown",
    }
    row.update(values)
    record = AiUsageRecord(**row)
    db.add(record)
    await db.commit()
    return record


async def unchanged(_db: AsyncSession) -> None:
    """A recheck that finds nothing changed."""


async def run(**overrides: Any) -> gateway.InferenceOutcome:
    kwargs: dict[str, Any] = {
        "actor": ACTOR,
        "action": AiAction.INFERENCE_TEST,
        "provider": AiProvider.OPENAI,
        "model": "gpt-test",
        "prompt": INFERENCE_PROMPT,
        "approved": None,
        "retry_of": None,
        "recheck": unchanged,
    }
    kwargs.update(overrides)
    return await gateway.run_inference(gateway.independent_session, **kwargs)


def ok_response(httpx_mock: HTTPXMock, usage: object = None) -> None:
    body: dict[str, Any] = {"choices": [{"message": {"content": SENTINEL}}]}
    if usage is not None:
        body["usage"] = usage
    httpx_mock.add_response(url=CHAT_URL, json=body)


async def committed(db: AsyncSession, month: tuple[int, int] = (2026, 11)) -> Decimal:
    return await gateway.committed_spend(db, *gateway.month_bounds(*month))


class BlockingAdapter:
    """Holds every inference open until released, so requests stay in flight."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.entered = asyncio.Event()
        self.calls = 0

    async def inference_test(self, api_key: str, model: str, **_: object) -> AdapterUsage:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return AdapterUsage(input_tokens=3, output_tokens=1)


# ── accounting per outcome ─────────────────────────────────────────────────


async def test_success_records_provider_usage_and_estimated_cost(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock, {"prompt_tokens": 12, "completion_tokens": 7})

    outcome = await run()

    assert outcome.ok is True
    assert (outcome.input_tokens, outcome.output_tokens) == (12, 7)
    # (12 * $1 + 7 * $2) / 1e6
    assert outcome.cost_usd == Decimal("0.000026")
    [row] = await records(db_session)
    assert row.id == outcome.record_id
    assert (row.status, row.billable, row.usage_source, row.cost_source) == (
        "succeeded",
        "yes",
        "provider_reported",
        "estimated",
    )
    assert (row.input_tokens, row.output_tokens) == (12, 7)
    assert row.reserved_usd == Decimal("0.002142")  # (94 * 1 + 1024 * 2) / 1e6
    assert row.cost_usd == Decimal("0.000026")
    assert row.completed_at is not None and row.latency_ms is not None
    assert row.actor_label == "analyst-one"
    # Committed spend uses the known cost, not the reservation: no double count.
    assert await committed(db_session) == Decimal("0.000026")
    # The policy's max_output_tokens is OpenAI's max_completion_tokens.
    sent = json.loads(httpx_mock.get_request().content)  # type: ignore[union-attr]
    assert sent["max_completion_tokens"] == 1024
    assert "max_tokens" not in sent


async def test_success_without_usage_keeps_tokens_and_cost_unknown(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock)

    outcome = await run()

    assert outcome.ok is True
    assert outcome.input_tokens is None and outcome.cost_usd is None
    [row] = await records(db_session)
    assert (row.status, row.billable) == ("succeeded", "yes")
    assert row.input_tokens is None and row.output_tokens is None
    assert row.cost_usd is None
    assert (row.usage_source, row.cost_source) == ("unknown", "unknown")
    # Billed but cost unknown: the reservation stays committed.
    assert await committed(db_session) == Decimal("0.002142")


@pytest.mark.parametrize(
    ("status_code", "category", "billable"),
    [
        (400, AiErrorCategory.PROVIDER_ERROR, "no"),
        (401, AiErrorCategory.INVALID_CREDENTIALS, "no"),
        (403, AiErrorCategory.PERMISSION_DENIED, "no"),
        (404, AiErrorCategory.MODEL_UNAVAILABLE, "no"),
        (429, AiErrorCategory.RATE_LIMITED, "unknown"),
        (500, AiErrorCategory.PROVIDER_ERROR, "unknown"),
        (503, AiErrorCategory.PROVIDER_ERROR, "unknown"),
    ],
)
async def test_provider_errors_are_failed_with_contract_billability(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],
    httpx_mock: HTTPXMock,
    status_code: int,
    category: AiErrorCategory,
    billable: str,
) -> None:
    await set_price(db_session)
    httpx_mock.add_response(url=CHAT_URL, status_code=status_code, text=SENTINEL)

    outcome = await run()

    assert outcome.ok is False
    assert outcome.error is not None and outcome.error.category == category
    [row] = await records(db_session)
    assert (row.status, row.billable, row.error_category) == ("failed", billable, category.value)
    assert row.input_tokens is None and row.cost_usd is None
    expected = Decimal(0) if billable == "no" else Decimal("0.002142")
    assert await committed(db_session) == expected


async def test_timeout_after_send_is_failed_and_possibly_billable(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=CHAT_URL)

    outcome = await run()

    assert outcome.error is not None and outcome.error.category == AiErrorCategory.TIMEOUT
    [row] = await records(db_session)
    assert (row.status, row.billable, row.error_category) == ("failed", "unknown", "timeout")
    assert await committed(db_session) == Decimal("0.002142")


async def test_connection_refused_is_failed_and_not_billable(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=CHAT_URL)

    outcome = await run()

    assert outcome.error is not None and outcome.error.category == AiErrorCategory.NETWORK_ERROR
    [row] = await records(db_session)
    assert (row.status, row.billable) == ("failed", "no")
    assert await committed(db_session) == Decimal(0)


async def test_cancellation_after_dispatch_is_reconciled_then_reraised(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)
    adapter = BlockingAdapter()
    task = asyncio.create_task(run(adapter=adapter))
    await asyncio.wait_for(adapter.entered.wait(), 5)
    [row] = await records(db_session)
    assert row.status == "reserved"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    [row] = await records(db_session)
    assert (row.status, row.billable) == ("cancelled", "unknown")
    assert row.input_tokens is None and row.cost_usd is None
    assert row.completed_at is not None
    assert await committed(db_session) == Decimal("0.002142")


async def test_unexpected_adapter_exception_is_reconciled_and_propagates(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)

    class Exploding:
        async def inference_test(self, *_: object, **__: object) -> AdapterUsage:
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        await run(adapter=Exploding())
    [row] = await records(db_session)
    assert (row.status, row.billable, row.error_category) == ("failed", "unknown", "provider_error")


async def test_committed_spend_counts_each_record_exactly_once(
    db_session: AsyncSession,
) -> None:
    """Every status/billable combination contributes one number; SQL == Python."""
    await add_record(
        db_session,
        status="succeeded",
        billable="yes",
        cost_usd=Decimal("0.1"),
        reserved_usd=Decimal("5"),
    )
    await add_record(db_session, status="succeeded", billable="yes", reserved_usd=Decimal("0.2"))
    await add_record(db_session, status="failed", billable="unknown", reserved_usd=Decimal("0.3"))
    await add_record(db_session, status="failed", billable="no", reserved_usd=Decimal("7"))
    await add_record(db_session, status="cancelled", billable="unknown", reserved_usd=None)
    await add_record(db_session, status="reserved", billable="unknown", reserved_usd=Decimal("0.4"))

    python_total = sum(
        (
            gateway.committed_contribution(
                status=r.status,
                billable=r.billable,
                reserved_usd=r.reserved_usd,
                cost_usd=r.cost_usd,
            )
            for r in await records(db_session)
        ),
        Decimal(0),
    )
    assert python_total == Decimal("1.0")
    assert await committed(db_session) == Decimal("1.000000")


# ── reconcile once ─────────────────────────────────────────────────────────


async def test_reconcile_applies_exactly_once(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    record = await add_record(
        db_session, status="reserved", billable="unknown", reserved_usd=Decimal("0.5")
    )
    pricing = gateway.Pricing(Decimal("1"), Decimal("1"))

    first = await gateway.reconcile(
        gateway.independent_session,
        record.id,
        status=gateway.UsageStatus.SUCCEEDED,
        billable=gateway.Billable.YES,
        usage=AdapterUsage(10, 10),
        pricing=pricing,
        latency_ms=5,
        error_category=None,
    )
    second = await gateway.reconcile(
        gateway.independent_session,
        record.id,
        status=gateway.UsageStatus.CANCELLED,
        billable=gateway.Billable.UNKNOWN,
        usage=None,
        pricing=pricing,
        latency_ms=None,
        error_category=None,
    )

    assert (first, second) == (True, False)
    [row] = await records(db_session)
    assert (row.status, row.input_tokens, row.cost_usd) == ("succeeded", 10, Decimal("0.00002"))


# ── unpriced models ────────────────────────────────────────────────────────


async def test_unpriced_model_is_blocked_by_default_before_dispatch(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()

    assert caught.value.status_code == 409
    assert caught.value.error.category == AiErrorCategory.MODEL_BLOCKED_UNPRICED
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


async def test_unpriced_model_permitted_has_null_reservation_and_unknown_cost(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_policy(db_session, unpriced_model_policy="permit")
    ok_response(httpx_mock, {"prompt_tokens": 5, "completion_tokens": 1})

    outcome = await run()

    assert outcome.ok is True
    [row] = await records(db_session)
    assert row.reserved_usd is None
    assert (row.input_tokens, row.output_tokens) == (5, 1)
    assert row.cost_usd is None and row.cost_source == "unknown"
    assert row.usage_source == "provider_reported"
    assert await committed(db_session) == Decimal(0)


# ── budget ─────────────────────────────────────────────────────────────────


async def test_budget_exceeded_is_rejected_before_any_provider_call(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session, input_price=EXPENSIVE, output_price=EXPENSIVE)
    await set_policy(db_session, monthly_budget_usd=Decimal("1.5"))
    await add_record(db_session, cost_usd=Decimal("0.5"), started_at=NOW - timedelta(days=1))

    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()

    assert caught.value.status_code == 402
    assert caught.value.error.category == AiErrorCategory.BUDGET_EXCEEDED
    assert httpx_mock.get_requests() == []
    assert len(await records(db_session)) == 1  # only the seeded record


async def test_budget_admits_when_reservation_fits(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session, input_price=EXPENSIVE, output_price=EXPENSIVE)
    await set_policy(db_session, monthly_budget_usd=Decimal("1.118"))
    ok_response(httpx_mock, {"prompt_tokens": 1, "completion_tokens": 1})

    outcome = await run()  # 0 + 1.118 is not > 1.118

    assert outcome.ok is True


async def test_utc_month_boundary_for_budget_and_period(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session, input_price=EXPENSIVE, output_price=EXPENSIVE)
    await set_policy(db_session, monthly_budget_usd=Decimal("2"))
    last_second = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    first_second = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    await add_record(db_session, cost_usd=Decimal("1"), started_at=last_second)

    assert await committed(db_session, (2026, 11)) == Decimal("1.000000")
    assert await committed(db_session, (2026, 12)) == Decimal(0)

    # Still November: 1 + 1.118 > 2.
    clock[0] = last_second
    with pytest.raises(gateway.GatewayRejectionError):
        await run()

    # December starts at 00:00 UTC: the November record no longer counts.
    clock[0] = first_second
    ok_response(httpx_mock, {"prompt_tokens": 1, "completion_tokens": 1})
    outcome = await run()
    assert outcome.ok is True
    december = [r for r in await records(db_session) if r.id == outcome.record_id]
    assert gateway.as_utc(december[0].started_at) == first_second


async def test_month_bounds_are_utc_calendar_months() -> None:
    assert gateway.month_bounds(2026, 11) == (
        datetime(2026, 11, 1, tzinfo=UTC),
        datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert gateway.month_bounds(2026, 12) == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )


# ── concurrency and rate ───────────────────────────────────────────────────


async def test_concurrency_limit_counts_in_flight_requests(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)
    await set_policy(db_session, max_concurrent_requests=2, max_requests_per_minute=100)
    first, second = BlockingAdapter(), BlockingAdapter()
    task_one = asyncio.create_task(run(adapter=first))
    await asyncio.wait_for(first.entered.wait(), 5)
    task_two = asyncio.create_task(run(adapter=second))
    await asyncio.wait_for(second.entered.wait(), 5)

    third = BlockingAdapter()
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run(adapter=third)
    assert caught.value.status_code == 429
    assert caught.value.error.category == AiErrorCategory.CONCURRENCY_LIMIT
    assert third.calls == 0

    # One at a time: the tests share one SQLite connection (see conftest), so
    # two reconciles must not interleave. PostgreSQL concurrency is covered by
    # tests/test_postgres_ai_usage.py.
    first.release.set()
    assert (await task_one).ok
    second.release.set()
    assert (await task_two).ok
    # Once settled, a new request is admitted again.
    third.release.set()
    assert (await run(adapter=third)).ok
    assert [r.status for r in await records(db_session)] == ["succeeded"] * 3


async def test_per_minute_rate_counts_every_record_including_failures(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)
    await set_policy(db_session, max_requests_per_minute=3, max_concurrent_requests=50)
    await add_record(
        db_session, status="failed", billable="no", started_at=NOW - timedelta(seconds=61)
    )
    for seconds in (50, 30, 1):
        await add_record(
            db_session, status="failed", billable="no", started_at=NOW - timedelta(seconds=seconds)
        )

    blocked = BlockingAdapter()
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run(adapter=blocked)
    assert caught.value.error.category == AiErrorCategory.LOCAL_RATE_LIMITED
    assert caught.value.status_code == 429
    assert blocked.calls == 0

    # 11 seconds later the record from 50 seconds ago has left the window.
    clock[0] = NOW + timedelta(seconds=11)
    allowed = BlockingAdapter()
    allowed.release.set()
    assert (await run(adapter=allowed)).ok


async def test_checks_run_in_contract_order(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    """Unpriced beats concurrency, which beats rate, which beats budget."""
    await set_policy(
        db_session, max_concurrent_requests=1, max_requests_per_minute=1, monthly_budget_usd=0
    )
    await add_record(db_session, status="reserved", billable="unknown", reserved_usd=Decimal(1))

    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.MODEL_BLOCKED_UNPRICED

    await set_price(db_session)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.CONCURRENCY_LIMIT

    await set_policy(db_session, max_concurrent_requests=5)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.LOCAL_RATE_LIMITED

    await set_policy(db_session, max_requests_per_minute=5)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.BUDGET_EXCEEDED


async def test_stale_reservation_frees_concurrency_but_still_counts_as_spend(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session, input_price=EXPENSIVE, output_price=EXPENSIVE)
    await set_policy(db_session, max_concurrent_requests=1, monthly_budget_usd=Decimal("2"))
    orphan_started = NOW - gateway.STALE_RESERVATION_AFTER - timedelta(seconds=1)
    await add_record(
        db_session,
        status="reserved",
        billable="unknown",
        reserved_usd=Decimal("0.9"),
        started_at=orphan_started,
    )
    assert await committed(db_session) == Decimal("0.900000")

    # Concurrency 1 is not taken by the stale reservation, but its 0.9 plus
    # this request's 1.118 exceeds the budget of 2.
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.BUDGET_EXCEEDED

    await set_policy(db_session, monthly_budget_usd=Decimal("3"))
    ok_response(httpx_mock, {"prompt_tokens": 1, "completion_tokens": 1})
    assert (await run()).ok


async def test_fresh_reservation_still_holds_concurrency(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)
    await set_policy(db_session, max_concurrent_requests=1)
    await add_record(
        db_session,
        status="reserved",
        billable="unknown",
        started_at=NOW - gateway.STALE_RESERVATION_AFTER + timedelta(seconds=1),
    )
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.CONCURRENCY_LIMIT


async def test_live_long_completion_reservation_holds_concurrency(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)
    await set_policy(db_session, max_concurrent_requests=1)
    await add_record(
        db_session,
        status="reserved",
        billable="unknown",
        action=AiAction.THREAT_RESEARCH,
        started_at=NOW - timedelta(seconds=COMPLETION_TIMEOUT_SECONDS - 1),
    )
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.CONCURRENCY_LIMIT


async def test_truncated_completion_is_succeeded_and_billable(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    httpx_mock.add_response(
        url=CHAT_URL,
        json={
            "choices": [{"finish_reason": "length", "message": {"content": SENTINEL}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1024},
        },
    )
    outcome = await run()
    assert outcome.ok and outcome.truncated
    row = (await records(db_session))[0]
    assert row.status == "succeeded"
    assert row.billable == "yes"


def test_stale_bound_exceeds_the_longest_dispatch() -> None:
    longest = max(gateway._dispatch_timeout(action) for action in AiAction)
    assert longest == COMPLETION_TIMEOUT_SECONDS
    # The clock starts at admission, and the interrupted dispatch must still settle.
    assert (
        gateway.PRE_DISPATCH_SECONDS
        + longest
        + gateway.DISPATCH_GRACE_SECONDS
        + gateway.SETTLEMENT_MARGIN_SECONDS
        < gateway.STALE_RESERVATION_AFTER.total_seconds()
    )
    assert gateway.SETTLEMENT_MARGIN_SECONDS >= 30
    assert longest == 300


def test_the_proxy_and_the_browser_outlast_both_calls() -> None:
    """call < dispatch < stale, and two whole calls < nginx < browser."""
    root = Path(__file__).resolve().parents[2]
    config = (root / "frontend/nginx/default.conf").read_text()
    block = config.split("location = /api/v1/threat-intel/generate-report", 1)[1].split("}", 1)[0]
    proxy = re.search(r"proxy_read_timeout (\d+)s;", block)
    client = (root / "frontend/src/api/threatIntel.ts").read_text()
    browser = re.search(r"GENERATE_REPORT_TIMEOUT_MS = ([\d_]+)", client)
    assert proxy is not None and browser is not None
    dispatch = COMPLETION_TIMEOUT_SECONDS + gateway.DISPATCH_GRACE_SECONDS
    assert dispatch > COMPLETION_TIMEOUT_SECONDS
    assert dispatch < gateway.STALE_RESERVATION_AFTER.total_seconds()
    both = 2 * (gateway.PRE_DISPATCH_SECONDS + dispatch + gateway.SETTLEMENT_MARGIN_SECONDS)
    assert both < int(proxy[1]) < int(browser[1]) / 1000


@pytest.mark.parametrize("action", list(AiAction))
async def test_dispatch_is_bounded_by_wall_clock(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    action: AiAction,
) -> None:
    """A response dripping in satisfies every per-operation timeout."""
    await set_price(db_session)
    monkeypatch.setattr(gateway, "DISPATCH_GRACE_SECONDS", 0.1)
    limited = (
        "REQUEST_TIMEOUT_SECONDS"
        if action is AiAction.INFERENCE_TEST
        else "COMPLETION_TIMEOUT_SECONDS"
    )
    monkeypatch.setattr(gateway, limited, 0.1)

    class Drip(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            for _ in range(400):
                await asyncio.sleep(0.02)
                yield b" "

    httpx_mock.add_response(stream=Drip())
    approved = (
        None
        if action is AiAction.INFERENCE_TEST
        else mint_test_approval(
            content=INFERENCE_PROMPT,
            item_refs=(),
            web_tools=action is AiAction.THREAT_RESEARCH,
        )
    )
    if action is AiAction.THREAT_RESEARCH:
        monkeypatch.setattr(OpenAiAdapter, "supports_web_research", lambda *_: True)
    started = perf_counter()
    outcome = await run(action=action, approved=approved)
    assert perf_counter() - started < 4

    assert not outcome.ok
    assert outcome.error is not None
    assert outcome.error.category == AiErrorCategory.TIMEOUT
    (row,) = await records(db_session)
    assert outcome.record_id == row.id
    assert (row.status, row.billable, row.error_category) == ("failed", "unknown", "timeout")


async def test_adapter_timeout_fires_before_the_wall_clock(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the adapter knows a connect timeout sent nothing, so is not billable."""
    await set_price(db_session)
    monkeypatch.setattr(gateway, "REQUEST_TIMEOUT_SECONDS", 0.1)

    class ConnectTimeout:
        async def inference_test(self, *args: Any, **kwargs: Any) -> AdapterUsage:
            await asyncio.sleep(0.15)
            raise AiAdapterError(make_ai_error(AiErrorCategory.TIMEOUT), sent=False)

    outcome = await run(adapter=cast("Any", ConnectTimeout()))
    assert not outcome.ok
    (row,) = await records(db_session)
    assert (row.billable, row.error_category) == ("no", "timeout")


async def test_caller_cancellation_is_cancelled_not_timed_out(
    db_session: AsyncSession, configured: None, clock: list[datetime]
) -> None:
    await set_price(db_session)
    adapter = BlockingAdapter()
    task = asyncio.create_task(run(adapter=cast("Any", adapter)))
    await adapter.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.gather(*gateway._pending)
    (row,) = await records(db_session)
    assert (row.status, row.billable, row.error_category) == ("cancelled", "unknown", None)


# ── pre-dispatch failures release the reservation ──────────────────────────


async def test_before_dispatch_failure_releases_reservation_and_sends_nothing(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)

    async def audit_down() -> None:
        assert len(await records(db_session)) == 1  # reserved while the hook runs
        raise HTTPException(status_code=503, detail="Audit log unavailable")

    with pytest.raises(HTTPException):
        await run(before_dispatch=audit_down)

    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


class Hook:
    """A ``before_dispatch`` that waits until released."""

    def __init__(self) -> None:
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def __call__(self) -> None:
        self.entered.set()
        await self.release.wait()


async def test_stuck_hook_cannot_outlive_its_reservation(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's case: a hook held past the stale window, then let go."""
    await set_price(db_session)
    await set_policy(db_session, max_concurrent_requests=1)
    hook, first, second = Hook(), BlockingAdapter(), BlockingAdapter()
    stuck = asyncio.create_task(run(adapter=cast("Any", first), before_dispatch=hook))
    await hook.entered.wait()
    clock[0] += gateway.STALE_RESERVATION_AFTER + timedelta(seconds=1)
    other = asyncio.create_task(run(adapter=cast("Any", second)))
    await second.entered.wait()  # admitted: the first no longer counts

    hook.release.set()
    with pytest.raises(gateway.PreDispatchTimeoutError) as excinfo:
        await stuck
    assert excinfo.value.status_code == 503
    assert first.calls == 0
    second.release.set()
    assert (await other).ok
    assert [row.status for row in await records(db_session)] == ["succeeded"]


async def test_pre_dispatch_phase_is_bounded(
    db_session: AsyncSession, configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await set_price(db_session)
    await set_policy(db_session, max_concurrent_requests=1)
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.1)
    hook, adapter = Hook(), BlockingAdapter()
    with pytest.raises(gateway.PreDispatchTimeoutError):
        await asyncio.wait_for(run(adapter=cast("Any", adapter), before_dispatch=hook), 5)
    assert adapter.calls == 0
    assert await records(db_session) == []  # released: the slot is free again
    adapter.release.set()
    monkeypatch.undo()
    assert (await run(adapter=cast("Any", adapter))).ok


async def test_the_phase_is_timed_from_admission(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],  # Still: the event-loop clock alone must refuse.
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Time spent inside admission, after the reservation's timestamp, counts."""
    await set_price(db_session)
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.2)
    original = gateway._admit

    async def slow(*args: Any, **kwargs: Any) -> Any:
        admitted = await original(*args, **kwargs)
        await asyncio.sleep(0.3)
        return admitted

    monkeypatch.setattr(gateway, "_admit", slow)
    adapter = BlockingAdapter()
    adapter.release.set()
    with pytest.raises(gateway.PreDispatchTimeoutError):
        await run(adapter=cast("Any", adapter))
    assert adapter.calls == 0
    assert await records(db_session) == []


async def test_a_hook_that_swallows_the_timeout_still_sends_nothing(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],  # Still: the event-loop clock alone must refuse.
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await set_price(db_session)
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.1)

    async def stubborn() -> None:
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()

    adapter = BlockingAdapter()
    adapter.release.set()
    with pytest.raises(gateway.PreDispatchTimeoutError):
        await run(adapter=cast("Any", adapter), before_dispatch=stubborn)
    assert adapter.calls == 0
    assert await records(db_session) == []


async def test_a_hooks_own_timeout_error_is_not_relabelled(
    db_session: AsyncSession, configured: None
) -> None:
    await set_price(db_session)

    async def failing() -> None:
        raise TimeoutError("the hook's own")

    with pytest.raises(TimeoutError, match="the hook's own"):
        await run(before_dispatch=failing)
    assert await records(db_session) == []


@pytest.mark.parametrize("change", ["deleted", "settled"])
async def test_a_reservation_lost_before_dispatch_sends_nothing(
    db_session: AsyncSession, configured: None, change: str
) -> None:
    await set_price(db_session)

    async def lose() -> None:
        if change == "deleted":
            await db_session.execute(delete(AiUsageRecord))
        else:
            await db_session.execute(update(AiUsageRecord).values(status="failed"))
        await db_session.commit()

    adapter = BlockingAdapter()
    with pytest.raises(gateway.PreDispatchTimeoutError):
        await run(adapter=cast("Any", adapter), before_dispatch=lose)
    assert adapter.calls == 0
    expected = [] if change == "deleted" else ["failed"]
    assert [row.status for row in await records(db_session)] == expected


async def test_a_slow_recheck_is_bounded_too(
    db_session: AsyncSession, configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await set_price(db_session)
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.1)

    async def stuck(*_args: Any) -> bool:
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(gateway, "_still_reserved", stuck)
    adapter = BlockingAdapter()
    with pytest.raises(gateway.PreDispatchTimeoutError):
        await asyncio.wait_for(run(adapter=cast("Any", adapter)), 5)
    assert adapter.calls == 0


async def test_a_stuck_release_does_not_hold_the_caller(
    db_session: AsyncSession, configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await set_price(db_session)
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.1)
    monkeypatch.setattr(gateway, "RELEASE_WAIT_SECONDS", 0.1)
    go, original = asyncio.Event(), gateway._release

    async def stuck(*args: Any) -> None:
        await go.wait()
        await original(*args)

    monkeypatch.setattr(gateway, "_release", stuck)
    started = perf_counter()
    with pytest.raises(gateway.PreDispatchTimeoutError):
        await asyncio.wait_for(run(before_dispatch=Hook()), 10)
    assert perf_counter() - started < 8
    go.set()
    await asyncio.gather(*gateway._pending)
    assert await records(db_session) == []


@pytest.mark.parametrize("times", [1, 3])
async def test_cancellation_before_dispatch_releases_and_sends_nothing(
    db_session: AsyncSession, configured: None, times: int
) -> None:
    await set_price(db_session)
    hook, adapter = Hook(), BlockingAdapter()
    task = asyncio.create_task(run(adapter=cast("Any", adapter), before_dispatch=hook))
    await hook.entered.wait()
    for _ in range(times):
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.gather(*gateway._pending)
    assert adapter.calls == 0
    assert await records(db_session) == []


@pytest.mark.parametrize("times", [1, 3])
async def test_cancellation_during_reconciliation_keeps_the_known_outcome(
    db_session: AsyncSession,
    configured: None,
    monkeypatch: pytest.MonkeyPatch,
    times: int,
) -> None:
    """The answer arrived, so it was billed: recording less would understate spend."""
    await set_price(db_session)
    entered, go, original = asyncio.Event(), asyncio.Event(), gateway.reconcile
    settled: list[bool] = []

    async def paused(*args: Any, **kwargs: Any) -> bool:
        entered.set()
        await go.wait()
        settled.append(await original(*args, **kwargs))
        return settled[-1]

    monkeypatch.setattr(gateway, "reconcile", paused)
    adapter = BlockingAdapter()
    adapter.release.set()
    task = asyncio.create_task(run(adapter=cast("Any", adapter)))
    await entered.wait()
    for _ in range(times):
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()
    await asyncio.gather(*gateway._pending)
    assert settled == [True]
    [row] = await records(db_session)
    assert (row.status, row.billable, row.input_tokens, row.output_tokens) == (
        "succeeded", "yes", 3, 1,
    )  # fmt: skip
    assert row.cost_usd is not None


async def test_undecryptable_key_releases_reservation(
    db_session: AsyncSession, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    db_session.add(
        AiProviderConfig(provider=AiProvider.OPENAI, credentials_encrypted=b"not-a-token")
    )
    await db_session.commit()
    await set_price(db_session)

    outcome = await run()

    assert outcome.ok is False and outcome.record_id is None
    assert outcome.error is not None and outcome.error.category == AiErrorCategory.PROVIDER_ERROR
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


async def test_not_configured_is_rejected_without_record(
    db_session: AsyncSession, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.status_code == 409
    assert caught.value.error.category == AiErrorCategory.NOT_CONFIGURED
    assert await records(db_session) == []


# ── content approval ───────────────────────────────────────────────────────

REPORT_GENERATION = cast("AiAction", "report_generation")  # stand-in: not exposed yet


@pytest.mark.parametrize(
    "approved",
    [
        None,
        mint_test_approval(provider=AiProvider.ANTHROPIC),
        mint_test_approval(model="gpt-other"),
        mint_test_approval(content="something else"),
    ],
    ids=["missing", "other-provider", "other-model", "other-content"],
)
async def test_content_bearing_action_requires_matching_approval(
    db_session: AsyncSession,
    configured: None,
    httpx_mock: HTTPXMock,
    approved: ApprovedOutbound | None,
) -> None:
    await set_price(db_session)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run(action=REPORT_GENERATION, prompt="approved content", approved=approved)

    assert caught.value.status_code == 403
    assert caught.value.error.category == AiErrorCategory.SHARING_NOT_APPROVED
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


def test_matching_approval_passes_the_check() -> None:
    gateway.require_approval(
        REPORT_GENERATION, AiProvider.OPENAI, "gpt-test", "approved content", mint_test_approval()
    )


async def test_inference_test_refuses_any_prompt_but_the_fixed_one(
    db_session: AsyncSession, configured: None, httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run(
            prompt="Summarise report 42",
            approved=mint_test_approval(content="Summarise report 42"),
        )
    assert caught.value.error.category == AiErrorCategory.SHARING_NOT_APPROVED
    assert httpx_mock.get_requests() == []


# ── metadata only ──────────────────────────────────────────────────────────


async def test_usage_records_never_hold_secrets_prompts_or_responses(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock, {"prompt_tokens": 1, "completion_tokens": 1})
    await run()
    httpx_mock.add_response(url=CHAT_URL, status_code=500, json={"error": SENTINEL})
    await run()

    dumped = json.dumps([list(row) for row in await records(db_session)], default=str)
    for forbidden in (FAKE_KEY, FAKE_KEY[-4:], INFERENCE_PROMPT, SENTINEL):
        assert forbidden not in dumped


def test_billability_mapping_for_unsent_and_refused_requests() -> None:
    def err(**kwargs: Any) -> AiAdapterError:
        from cti.services.ai.base import make_ai_error

        return AiAdapterError(make_ai_error(AiErrorCategory.PROVIDER_ERROR), **kwargs)

    assert gateway.billable_for_error(err(sent=False)) == gateway.Billable.NO
    assert gateway.billable_for_error(err(status_code=401)) == gateway.Billable.NO
    assert gateway.billable_for_error(err(status_code=402)) == gateway.Billable.UNKNOWN
    assert gateway.billable_for_error(err(status_code=None)) == gateway.Billable.UNKNOWN


def test_reservation_bound_is_bytes_plus_overhead_and_rounds_up() -> None:
    pricing = gateway.Pricing(Decimal("3"), Decimal("15"))
    prompt = "é" * 10  # 20 UTF-8 bytes
    assert gateway.input_token_upper_bound(prompt) == 84
    # (84 * 3 + 100 * 15) / 1e6 = 0.001752
    assert gateway.reservation_upper_bound(prompt, 100, pricing) == Decimal("0.001752")
    assert gateway.reservation_upper_bound(
        "x", 1, gateway.Pricing(Decimal("0.0001"), 0)
    ) == Decimal("0.000001")
    assert gateway.reservation_upper_bound(prompt, 100, None) is None


# ── Web research (#44) ─────────────────────────────────────────────────────

MESSAGES_URL = "https://api.anthropic.com/v1/messages"
WEB_MODEL = "claude-sonnet-5"


@pytest.fixture
async def anthropic(db_session: AsyncSession) -> None:
    db_session.add(
        AiProviderConfig(
            provider=AiProvider.ANTHROPIC,
            credentials_encrypted=encrypt_config({"api_key": FAKE_KEY}),
        )
    )
    db_session.add(
        AiModelPricing(
            provider="anthropic",
            model=WEB_MODEL,
            input_usd_per_mtok=Decimal("2"),
            output_usd_per_mtok=Decimal("10"),
        )
    )
    await db_session.commit()


def web_message(**usage: Any) -> dict[str, Any]:
    return {
        "content": [
            {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}},
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "url": "https://a.example/",
                        "encrypted_content": "Eqg",
                    }
                ],
            },
            {"type": "text", "text": SENTINEL},
        ],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 100,
            "server_tool_use": {"web_search_requests": 3},
            **usage,
        },
    }


async def run_research(model: str = WEB_MODEL, **overrides: Any) -> gateway.InferenceOutcome:
    provider = overrides.pop("provider", AiProvider.ANTHROPIC)
    return await run(
        action=AiAction.THREAT_RESEARCH,
        provider=provider,
        model=model,
        prompt="prompt",
        approved=mint_test_approval(
            provider=provider, model=model, content="prompt", web_tools=True
        ),
        **overrides,
    )


async def test_research_reserves_and_costs_the_searches_too(
    db_session: AsyncSession, anthropic: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=MESSAGES_URL, json=web_message())
    outcome = await run_research()
    (row,) = await records(db_session)
    # (6 + 64 prompt + 150,000 tool) x $2 + 16,000 x $10, per million, + 5 x $0.01
    assert row.reserved_usd == Decimal("0.510140")
    # 1,000 x $2 + 100 x $10, per million, + 3 x $0.01
    assert outcome.cost_usd == row.cost_usd == Decimal("0.033000")
    assert outcome.web is not None and outcome.web.searches == 1
    sent = httpx_mock.get_request()
    assert sent is not None
    body = json.loads(sent.content)
    assert [tool["name"] for tool in body["tools"]] == ["web_search", "web_fetch"]
    assert body["max_tokens"] == 16000
    assert body["output_config"] == {"effort": "medium"}


async def test_an_unreported_search_count_keeps_the_reservation(
    db_session: AsyncSession, anthropic: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=MESSAGES_URL, json=web_message(server_tool_use=None))
    outcome = await run_research()
    (row,) = await records(db_session)
    assert outcome.cost_usd is None and row.cost_usd is None
    assert await committed(db_session) == row.reserved_usd == Decimal("0.510140")


async def test_permitted_unpriced_research_has_an_unknown_cost(
    db_session: AsyncSession, anthropic: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_policy(db_session, unpriced_model_policy="permit")
    httpx_mock.add_response(url=MESSAGES_URL, json=web_message())
    await run_research("claude-mythos-preview")  # Has web tools, but no published price.
    (row,) = await records(db_session)
    assert (row.reserved_usd, row.cost_usd, row.cost_source) == (None, None, "unknown")


async def test_the_budget_covers_the_search_allowance(
    db_session: AsyncSession, anthropic: None, clock: list[datetime]
) -> None:
    await set_policy(db_session, monthly_budget_usd=Decimal("0.5"))
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run_research()
    assert caught.value.error.category == AiErrorCategory.BUDGET_EXCEEDED


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        (AiProvider.OPENAI, "gpt-test"),
        (AiProvider.XAI, "grok-4.7"),
        (AiProvider.OPENROUTER, "anthropic/claude-sonnet-5"),
        (AiProvider.ANTHROPIC, "claude-unlisted"),
    ],
)
async def test_a_model_without_web_tools_is_refused_before_anything(
    db_session: AsyncSession, provider: AiProvider, model: str, httpx_mock: HTTPXMock
) -> None:
    async def hook() -> None:
        raise AssertionError("the audit hook ran")

    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run_research(model, provider=provider, before_dispatch=hook)
    assert caught.value.status_code == 409
    assert caught.value.error.category == AiErrorCategory.WEB_RESEARCH_UNSUPPORTED
    assert "claude-sonnet-5" in caught.value.error.message
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


async def test_the_writer_never_gets_tools(
    db_session: AsyncSession, anthropic: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(
        url=MESSAGES_URL,
        json={"content": [{"type": "text", "text": "x"}], "stop_reason": "refusal"},
    )
    outcome = await run(
        action=AiAction.REPORT_WRITE,
        provider=AiProvider.ANTHROPIC,
        model=WEB_MODEL,
        prompt="prompt",
        approved=mint_test_approval(
            provider=AiProvider.ANTHROPIC, model=WEB_MODEL, content="prompt"
        ),
    )
    sent = httpx_mock.get_request()
    assert sent is not None and "tools" not in json.loads(sent.content)
    assert outcome.incomplete == AiErrorCategory.MODEL_REFUSED
    (row,) = await records(db_session)
    assert (row.status, row.billable) == ("succeeded", "yes")


@pytest.mark.parametrize(("limit", "sent_limit"), [(16000, 1024), (256, 256)])
async def test_an_inference_test_stays_small_whatever_the_limit(
    db_session: AsyncSession,
    configured: None,
    clock: list[datetime],
    httpx_mock: HTTPXMock,
    limit: int,
    sent_limit: int,
) -> None:
    await set_price(db_session, input_price=Decimal(0), output_price=EXPENSIVE)
    await set_policy(db_session, max_output_tokens=limit)
    ok_response(httpx_mock)
    await run()
    sent = httpx_mock.get_request()
    assert sent is not None
    assert json.loads(sent.content)["max_completion_tokens"] == sent_limit
    (row,) = await records(db_session)
    assert row.reserved_usd == Decimal(sent_limit) / 1000
    assert gateway.default_policy().max_output_tokens == 16000


# ── The last check before dispatch, and single use ─────────────────────────


class ChangedError(Exception):
    pass


def content_call(**overrides: Any) -> dict[str, Any]:
    return {
        "action": AiAction.REPORT_WRITE,
        "prompt": "approved content",
        "approved": mint_test_approval(),
        **overrides,
    }


async def test_the_recheck_runs_after_the_hook_with_its_own_session(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    order: list[str] = []

    async def hook() -> None:
        order.append("hook")

    async def recheck(db: AsyncSession) -> None:
        assert db is not db_session
        assert [r.status for r in await records(db)] == ["reserved"]
        assert httpx_mock.get_requests() == []
        order.append("recheck")

    ok_response(httpx_mock)
    outcome = await run(**content_call(before_dispatch=hook, recheck=recheck))
    assert outcome.ok and order == ["hook", "recheck"]


async def test_a_failed_recheck_sends_nothing_and_releases(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)

    async def recheck(_db: AsyncSession) -> None:
        raise ChangedError

    with pytest.raises(ChangedError):
        await run(**content_call(recheck=recheck))
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


async def test_a_stuck_recheck_is_bounded_like_the_hook(
    db_session: AsyncSession,
    configured: None,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await set_price(db_session)
    monkeypatch.setattr(gateway, "PRE_DISPATCH_SECONDS", 0.2)

    async def recheck(_db: AsyncSession) -> None:
        await asyncio.Event().wait()

    with pytest.raises(gateway.PreDispatchTimeoutError):
        await asyncio.wait_for(run(**content_call(recheck=recheck)), 10)
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


async def test_content_is_never_sent_without_a_recheck(
    db_session: AsyncSession, configured: None, httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run(**content_call(recheck=None))
    assert caught.value.error.category == AiErrorCategory.SHARING_NOT_APPROVED
    assert httpx_mock.get_requests() == []
    assert await records(db_session) == []


async def test_an_inference_test_needs_no_recheck(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock)
    assert (await run(recheck=None)).ok


async def test_an_approval_is_spent_by_its_first_use(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock)
    approved = mint_test_approval()
    assert (await run(**content_call(approved=approved))).ok
    for same in (approved, copy.copy(approved)):
        with pytest.raises(gateway.GatewayRejectionError) as caught:
            await run(**content_call(approved=same))
        assert caught.value.error.category == AiErrorCategory.SHARING_NOT_APPROVED
    assert len(httpx_mock.get_requests()) == 1
    assert len(await records(db_session)) == 1


async def test_two_sends_at_once_cannot_share_an_approval(
    db_session: AsyncSession, configured: None, httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock)
    call = content_call()
    results = await asyncio.gather(run(**call), run(**call), return_exceptions=True)
    assert [type(r) for r in results] == [
        gateway.InferenceOutcome,
        gateway.GatewayRejectionError,
    ]


async def test_the_same_content_can_be_approved_and_sent_again(
    db_session: AsyncSession, configured: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await set_price(db_session)
    ok_response(httpx_mock)
    ok_response(httpx_mock)
    for _ in range(2):
        assert (await run(**content_call(approved=mint_test_approval()))).ok


# ── Default prices (#44) ───────────────────────────────────────────────────


async def test_a_listed_model_is_priced_without_an_admin(
    db_session: AsyncSession, anthropic: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    await db_session.execute(delete(AiModelPricing))
    await db_session.commit()
    httpx_mock.add_response(url=MESSAGES_URL, json=web_message())
    outcome = await run_research()
    (row,) = await records(db_session)
    assert row.reserved_usd == Decimal("0.510140")
    assert outcome.cost_usd == row.cost_usd == Decimal("0.033000")
    # The default is not written down: a catalog update applies.
    assert (await db_session.execute(select(AiModelPricing.__table__))).all() == []


async def test_an_admin_price_wins_and_deleting_it_returns_to_the_default(
    db_session: AsyncSession, anthropic: None
) -> None:
    row = await db_session.get(AiModelPricing, ("anthropic", WEB_MODEL))
    assert row is not None
    row.input_usd_per_mtok, row.output_usd_per_mtok = Decimal("7"), Decimal("9")
    await db_session.commit()
    pricing = await gateway.read_pricing(db_session, AiProvider.ANTHROPIC, WEB_MODEL)
    assert pricing is not None
    assert (pricing.rates(1), pricing.source) == ((Decimal("7"), Decimal("9")), "admin")
    await db_session.delete(row)
    await db_session.commit()
    pricing = await gateway.read_pricing(db_session, AiProvider.ANTHROPIC, WEB_MODEL)
    assert pricing is not None
    assert (pricing.rates(1), pricing.source) == ((Decimal("2"), Decimal("10")), "default")


async def test_an_admin_price_has_no_tiers_of_the_default(db_session: AsyncSession) -> None:
    db_session.add(
        AiModelPricing(
            provider="anthropic",
            model="claude-haiku-5-5",
            input_usd_per_mtok=Decimal("0.05"),
            output_usd_per_mtok=Decimal("0.25"),
        )
    )
    await db_session.commit()
    pricing = await gateway.read_pricing(db_session, AiProvider.ANTHROPIC, "claude-haiku-5-5")
    assert pricing is not None
    assert pricing.rates(500_000) == (Decimal("0.05"), Decimal("0.25"))


async def test_a_default_price_counts_against_the_budget(
    db_session: AsyncSession, anthropic: None, clock: list[datetime]
) -> None:
    await db_session.execute(delete(AiModelPricing))
    await set_policy(db_session, monthly_budget_usd=Decimal("0.5"))
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run_research()
    assert caught.value.error.category == AiErrorCategory.BUDGET_EXCEEDED


async def test_an_unlisted_model_is_still_blocked(
    db_session: AsyncSession, configured: None
) -> None:
    with pytest.raises(gateway.GatewayRejectionError) as caught:
        await run()
    assert caught.value.error.category == AiErrorCategory.MODEL_BLOCKED_UNPRICED


async def test_reported_cache_writes_are_settled_at_their_factor(
    db_session: AsyncSession, anthropic: None, clock: list[datetime], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(
        url=MESSAGES_URL,
        json=web_message(
            cache_creation_input_tokens=10_000,
            cache_creation={"ephemeral_5m_input_tokens": 10_000, "ephemeral_1h_input_tokens": 0},
        ),
    )
    await run_research()
    (row,) = await records(db_session)
    # (1,000 + 10,000 x 1.25) x $2 + 100 x $10, per million, + 3 x $0.01
    assert (row.input_tokens, row.cost_usd) == (11_000, Decimal("0.058000"))
