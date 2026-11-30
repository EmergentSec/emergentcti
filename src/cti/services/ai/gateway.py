"""The single entry point for accounted AI inference (issue #17).

Binding contract: ``docs/superpowers/specs/2026-11-02-ai-usage-guardrails.md``.

Every billable provider call goes through :func:`run_inference`, which:

1. **Admits** the request in one short transaction that locks the usage-policy
   row. On PostgreSQL that is ``SELECT … FOR UPDATE``. SQLite ignores
   ``FOR UPDATE``, so the transaction starts with a no-op ``UPDATE`` of the
   policy row: that takes SQLite's single writer lock before anything is read,
   which serializes admissions just as well. Checks run in a fixed order:
   unpriced model and policy, concurrency, requests in the last 60 seconds, then
   the monthly budget. A rejection raises :class:`GatewayRejectionError` and writes
   no usage record. Admission inserts a ``reserved`` record and commits.
   The time until dispatch is bounded from the reservation's timestamp, and the
   reservation is checked again last thing, so a reservation that no longer
   counts toward concurrency is never dispatched.
2. **Dispatches** outside any database transaction, to exactly the requested
   provider and model, once, within a wall-clock limit. Nothing here retries or
   falls back.
3. **Reconciles** in a new transaction, exactly once per record: the
   ``UPDATE`` only matches while ``status = 'reserved'``. Cancellation during the
   provider call is reconciled as ``cancelled``/``unknown`` in a shielded task
   before the ``CancelledError`` propagates. Cancellation while reconciling a
   known outcome does not change it: a received answer stays
   ``succeeded``/``yes``, because it was billed.

If anything fails after admission but before the request is sent (the
``before_dispatch`` audit hook, decrypting the key, ``recheck``, the time limit), the
reservation is deleted through the same ``status = 'reserved'`` guard: a request that never left is
never recorded.

Usage records hold metadata only: never the prompt, the response, a provider
error body or a credential. Unknown tokens and costs stay ``NULL``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from sqlalchemy import Date, Integer, Numeric, case, cast, delete, func, or_, select, update
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement

from cti.core.security import decrypt_config
from cti.models.ai import AiProvider
from cti.models.ai_usage import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    AiAction,
    AiModelPricing,
    AiUsagePolicy,
    AiUsageRecord,
    Billable,
    CostSource,
    UnpricedModelPolicy,
    UsageSource,
    UsageStatus,
)
from cti.models.audit import ActorType
from cti.schemas.ai import AiErrorCategory
from cti.services.ai.anthropic_web import MAX_SEARCHES
from cti.services.ai.base import (
    COMPLETION_TIMEOUT_SECONDS,
    INFERENCE_PROMPT,
    REQUEST_TIMEOUT_SECONDS,
    AdapterUsage,
    AiAdapterError,
    CompletionOptions,
    make_ai_error,
)
from cti.services.ai.outbound import approval_is_sealed, seal_outcome
from cti.services.ai.outbound_types import ApprovedOutbound
from cti.services.ai.pricing_catalog import DefaultPrice, LongContext, default_price
from cti.services.ai.registry import get_adapter

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute
    from sqlalchemy.sql.elements import ColumnElement

    from cti.schemas.ai import AiError
    from cti.services.ai.base import AiProviderAdapter, WebActivity
    from cti.services.audit import Actor

    SessionContextFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]
    BeforeDispatch = Callable[[], Awaitable[None]]
    Recheck = Callable[[AsyncSession], Awaitable[None]]

logger = logging.getLogger(__name__)

#: Added to an action's timeout to bound its whole dispatch. The grace lets the
#: adapter's own timeout fire first, which knows whether anything was sent. It
#: must stay below the 60 seconds in :data:`STALE_RESERVATION_AFTER`.
DISPATCH_GRACE_SECONDS = 5.0
#: From a reservation's timestamp until its request is sent: the audit hook,
#: decrypting the key and the last check.
PRE_DISPATCH_SECONDS = 20.0
#: Kept free after the longest dispatch to settle its record.
SETTLEMENT_MARGIN_SECONDS = 30.0
#: How long a caller whose request was not sent waits for the release. A stuck
#: database keeps the (never dispatched) reservation; it goes stale.
RELEASE_WAIT_SECONDS = 5.0
#: A ``reserved`` record older than this is presumed orphaned (process crash):
#: it stops counting toward concurrency but its reservation still counts as spend.
#: Must exceed pre-dispatch + longest dispatch + grace + settlement margin
#: (20 + 300 + 5 + 30 < 360), or a live request would stop counting.
STALE_RESERVATION_AFTER = timedelta(
    seconds=max(REQUEST_TIMEOUT_SECONDS, COMPLETION_TIMEOUT_SECONDS) + 60
)
RATE_WINDOW = timedelta(seconds=60)
#: Extra input tokens allowed for per-message framing in the reservation bound.
INPUT_TOKEN_OVERHEAD = 64
#: The effort asked of models that support it. Medium: ``low`` makes fewer tool calls.
COMPLETION_EFFORT = "medium"
#: An inference test needs no more, whatever the policy allows reports.
INFERENCE_TEST_MAX_OUTPUT_TOKENS = 1024
#: Reserved for the tool results a research call reads. An **allowance**, not a
#: bound: no provider documents a limit on the size of search results, and the
#: search loop bills them again in every round.
WEB_INPUT_ALLOWANCE_TOKENS = 150_000
#: xAI's output cap does not cover reasoning (docs.x.ai chat-completions reference,
#: 2026-11-30), so its reservation adds this. An **allowance**, not a bound.
XAI_REASONING_ALLOWANCE_TOKENS = 32_000
#: Anthropic's $10 per 1,000 searches (2026-11-30).
#: platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool
WEB_SEARCH_USD: dict[AiProvider, Decimal] = {AiProvider.ANTHROPIC: Decimal("0.01")}
ACTIONS_IN_SCOPE: tuple[AiAction, ...] = tuple(AiAction)

_PER_MTOK = Decimal(1_000_000)
_ZERO = Decimal(0)
_USD_QUANTUM = Decimal("0.000001")
#: Provider responses that prove the request was refused without inference.
_NOT_BILLABLE_STATUSES = frozenset({400, 401, 403, 404})


# ── Session factory (test hook) ───────────────────────────────────────────

#: When set, the gateway opens sessions with this callable instead of
#: :data:`cti.core.database.async_session_factory` (see ``tests/conftest.py``).
_session_factory: SessionContextFactory | None = None


def independent_session() -> AbstractAsyncContextManager[AsyncSession]:
    """A new session, independent of the request's. The default ``db_factory``."""
    if _session_factory is not None:
        return _session_factory()
    from cti.core import database  # Late import: keeps engine creation lazy.

    return database.async_session_factory()


def _now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; every stored timestamp is UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# ── Errors and results ─────────────────────────────────────────────────────


class GatewayRejectionError(Exception):
    """Refused before dispatch. Nothing was sent and no usage record exists."""

    def __init__(self, status_code: int, category: AiErrorCategory) -> None:
        super().__init__(category.value)
        self.status_code = status_code
        self.error = make_ai_error(category)


#: Audit code of :class:`PreDispatchTimeoutError`.
PRE_DISPATCH_TIMEOUT = "pre_dispatch_timeout"


class PreDispatchTimeoutError(HTTPException):
    """Admitted, but not ready to send in time (or the reservation was lost).

    Nothing was sent and the reservation is released. An ``HTTPException`` like
    the audit hook's own failure, so callers handle both the same way: 503.
    """

    def __init__(self) -> None:
        super().__init__(
            status_code=503,
            detail="The AI request could not be started in time, so nothing was sent.",
        )


@dataclass(frozen=True, slots=True)
class Pricing:
    """The effective price of one model: the admin's, else the catalog's."""

    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal
    long_context: LongContext | None = None
    #: See :attr:`DefaultPrice.cache_write`.
    cache_write_usd_per_mtok: Decimal | None = None
    source: Literal["admin", "default"] = "admin"

    @property
    def input_factor(self) -> Decimal:
        if self.cache_write_usd_per_mtok is None:
            return Decimal(1)
        return self.cache_write_usd_per_mtok / self.input_usd_per_mtok

    def rates(self, input_tokens: int) -> tuple[Decimal, Decimal]:
        """Input and output price of a request with this many input tokens."""
        tier = self.long_context
        if tier is not None and input_tokens >= tier.above_tokens:
            return tier.input * self.input_factor, tier.output
        return self.input_usd_per_mtok * self.input_factor, self.output_usd_per_mtok


def default_pricing(price: DefaultPrice) -> Pricing:
    return Pricing(
        input_usd_per_mtok=price.input,
        output_usd_per_mtok=price.output,
        long_context=price.long_context,
        cache_write_usd_per_mtok=price.cache_write,
        source="default",
    )


@dataclass(frozen=True, slots=True)
class InferenceOutcome:
    """The result of one gateway call. ``record_id`` is None only when nothing
    was sent (the reservation was released before dispatch).

    ``text`` is in-memory only: usage records never store prompts or responses.
    ``truncated`` is the adapter's; see :class:`AdapterUsage` for what it misses.
    """

    ok: bool
    error: AiError | None
    latency_ms: int | None
    record_id: uuid.UUID | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_source: UsageSource = UsageSource.UNKNOWN
    cost_usd: Decimal | None = None
    cost_source: CostSource = CostSource.UNKNOWN
    text: str | None = None
    truncated: bool = False
    #: Why a complete HTTP answer must not be used; see :class:`AdapterUsage`.
    incomplete: AiErrorCategory | None = None
    stop_reason: str | None = None
    web: WebActivity | None = None
    #: Binds this answer to the approval it answers (``outbound.seal_outcome``).
    seal: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Admitted:
    record_id: uuid.UUID
    started_at: datetime
    #: Event-loop time at ``started_at``.
    started_loop_time: float
    credentials_encrypted: bytes
    max_output_tokens: int
    pricing: Pricing | None


# ── Money ──────────────────────────────────────────────────────────────────


def _usd(value: Decimal, rounding: str = ROUND_HALF_UP) -> Decimal:
    return value.quantize(_USD_QUANTUM, rounding=rounding)


def format_usd(value: Decimal | None) -> str | None:
    return None if value is None else str(_usd(Decimal(value)))


def input_token_upper_bound(prompt: str) -> int:
    """Every BPE token covers at least one byte, so bytes + framing bounds input."""
    return len(prompt.encode("utf-8")) + INPUT_TOKEN_OVERHEAD


def reservation_upper_bound(
    prompt: str,
    max_output_tokens: int,
    pricing: Pricing | None,
    *,
    web_search_usd: Decimal | None = None,
    reasoning_allowance: int = 0,
) -> Decimal | None:
    """The most this request can cost, or None when the model is unpriced.

    Rounded up, so the reservation never understates the bound. With web tools
    (``web_search_usd``, the price of one search) or a ``reasoning_allowance`` it is
    an allowance, not a bound.
    """
    if pricing is None:
        return None
    input_tokens = input_token_upper_bound(prompt)
    if web_search_usd is not None:
        input_tokens += WEB_INPUT_ALLOWANCE_TOKENS
    input_rate, output_rate = pricing.rates(input_tokens)
    total = (
        Decimal(input_tokens) * input_rate
        + Decimal(max_output_tokens + reasoning_allowance) * output_rate
    ) / _PER_MTOK
    if web_search_usd is not None:
        total += MAX_SEARCHES * web_search_usd
    return _usd(total, ROUND_CEILING)


def reasoning_allowance(provider: AiProvider) -> int:
    return XAI_REASONING_ALLOWANCE_TOKENS if provider is AiProvider.XAI else 0


def output_limit(action: AiAction, policy_limit: int) -> int:
    if action is AiAction.INFERENCE_TEST:
        return min(policy_limit, INFERENCE_TEST_MAX_OUTPUT_TOKENS)
    return policy_limit


def estimate_cost(
    input_tokens: int | None,
    output_tokens: int | None,
    pricing: Pricing | None,
    *,
    web: WebActivity | None = None,
    web_search_usd: Decimal | None = None,
    cache_write_extra: Decimal = _ZERO,
) -> Decimal | None:
    """A local estimate, only when all counts are known and the model is priced."""
    if pricing is None or input_tokens is None or output_tokens is None:
        return None
    fees = Decimal(0)
    if web_search_usd is not None:
        if web is None or web.billed_searches is None:
            return None
        fees = web.billed_searches * web_search_usd
    input_rate, output_rate = pricing.rates(input_tokens)
    total = (
        (Decimal(input_tokens) + cache_write_extra) * input_rate
        + Decimal(output_tokens) * output_rate
    ) / _PER_MTOK
    return _usd(total + fees)


def committed_amount() -> ColumnElement[Any]:
    """SQL: each record's single contribution to committed spend (see the contract)."""
    return case(
        (AiUsageRecord.cost_usd.is_not(None), AiUsageRecord.cost_usd),
        (
            or_(
                AiUsageRecord.status == UsageStatus.RESERVED.value,
                AiUsageRecord.billable.in_([Billable.YES.value, Billable.UNKNOWN.value]),
            ),
            func.coalesce(AiUsageRecord.reserved_usd, 0),
        ),
        else_=0,
    )


def committed_contribution(
    *, status: str, billable: str, reserved_usd: Decimal | None, cost_usd: Decimal | None
) -> Decimal:
    """Python mirror of :func:`committed_amount`, used by the usage report."""
    if cost_usd is not None:
        return Decimal(cost_usd)
    if status == UsageStatus.RESERVED.value or billable in (
        Billable.YES.value,
        Billable.UNKNOWN.value,
    ):
        return Decimal(reserved_usd) if reserved_usd is not None else Decimal(0)
    return Decimal(0)


# ── Periods ────────────────────────────────────────────────────────────────


def month_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    """``[YYYY-MM-01T00:00Z, next month)``: the accounting period, in UTC."""
    start = datetime(year, month, 1, tzinfo=UTC)
    end = (
        datetime(year + 1, 1, 1, tzinfo=UTC)
        if month == 12
        else datetime(year, month + 1, 1, tzinfo=UTC)
    )
    return start, end


class utc_day(FunctionElement[date]):  # noqa: N801 - SQL function naming
    """The UTC calendar day of a stored timestamp, on SQLite and PostgreSQL.

    PostgreSQL's ``timestamptz::date`` uses the session time zone, so the value
    is converted to UTC first. SQLite stores naive UTC text, so ``date()``
    already yields the UTC day.
    """

    type = Date()
    inherit_cache = True
    name = "utc_day"


@compiles(utc_day)
def _utc_day_default(element: utc_day, compiler: Any, **kw: Any) -> str:
    return f"date({compiler.process(element.clauses, **kw)})"


@compiles(utc_day, "postgresql")
def _utc_day_postgresql(element: utc_day, compiler: Any, **kw: Any) -> str:
    return f"CAST(timezone('UTC', {compiler.process(element.clauses, **kw)}) AS DATE)"


def current_month(now: datetime | None = None) -> tuple[int, int]:
    moment = as_utc(now or _now())
    return moment.year, moment.month


_MICROS_PER_USD = 1_000_000


def sum_usd(
    expression: ColumnElement[Any] | InstrumentedAttribute[Any], dialect: str
) -> ColumnElement[Any]:
    """SQL: an exact SUM of a six-place USD expression; 0 when nothing matches.

    PostgreSQL sums ``numeric`` exactly. SQLite's NUMERIC sums are binary
    floating point, so there each value is rounded to integer micro-dollars
    first and the integers are summed (exact up to SQLite's 64-bit integer
    range, about 9.2 trillion USD). Read the result with :func:`usd_from_sum`.
    """
    if dialect == "sqlite":
        micros = cast(func.round(expression * _MICROS_PER_USD), Integer)
        return func.coalesce(func.sum(micros), 0)
    return func.coalesce(func.sum(cast(expression, Numeric(14, 6))), 0)


def usd_from_sum(value: Any, dialect: str) -> Decimal:
    """The Decimal amount of a :func:`sum_usd` result, at six places."""
    if dialect == "sqlite":
        return Decimal(int(value or 0)).scaleb(-6)
    return _usd(Decimal(str(value or 0)))


async def committed_spend(db: AsyncSession, start: datetime, end: datetime) -> Decimal:
    dialect = db.get_bind().dialect.name
    total = await db.scalar(
        select(sum_usd(committed_amount(), dialect)).where(
            AiUsageRecord.started_at >= start, AiUsageRecord.started_at < end
        )
    )
    return _usd(usd_from_sum(total, dialect))


# ── Policy and pricing reads ───────────────────────────────────────────────


def default_policy() -> AiUsagePolicy:
    # Column defaults only apply on INSERT; set them for an unsaved instance too.
    return AiUsagePolicy(
        id=1,
        monthly_budget_usd=None,
        max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
        max_concurrent_requests=2,
        max_requests_per_minute=10,
        unpriced_model_policy=UnpricedModelPolicy.BLOCK.value,
    )


async def read_policy(db: AsyncSession) -> AiUsagePolicy:
    """The policy without locking (defaults if migration 011's row is absent)."""
    policy = await db.get(AiUsagePolicy, 1)
    return policy if policy is not None else default_policy()


async def _locked_policy(db: AsyncSession) -> AiUsagePolicy:
    if db.get_bind().dialect.name == "sqlite":
        # Take SQLite's writer lock before reading anything (see module docstring).
        await db.execute(update(AiUsagePolicy).where(AiUsagePolicy.id == 1).values(id=1))
    policy = await db.scalar(select(AiUsagePolicy).where(AiUsagePolicy.id == 1).with_for_update())
    if policy is None:  # Only without migration 011 (test schemas): create it.
        policy = default_policy()
        db.add(policy)
        await db.flush()
    return policy


async def read_pricing(db: AsyncSession, provider: AiProvider, model: str) -> Pricing | None:
    row = await db.get(AiModelPricing, (provider.value, model))
    if row is None:
        default = default_price(provider, model)
        return None if default is None else default_pricing(default)
    return Pricing(
        input_usd_per_mtok=Decimal(row.input_usd_per_mtok),
        output_usd_per_mtok=Decimal(row.output_usd_per_mtok),
    )


# ── Content approval ───────────────────────────────────────────────────────


def require_approval(
    action: AiAction,
    provider: AiProvider,
    model: str,
    prompt: str,
    approved: ApprovedOutbound | None,
) -> None:
    """``inference_test`` sends only the fixed prompt; content-bearing actions
    need an :class:`ApprovedOutbound`, unaltered since ``outbound`` sealed it, for
    exactly this provider, model and content (including skill-built research /
    report prompts)."""
    if action == AiAction.INFERENCE_TEST:
        if prompt != INFERENCE_PROMPT:
            raise GatewayRejectionError(403, AiErrorCategory.SHARING_NOT_APPROVED)
        return
    if type(prompt) is not str or not approval_is_sealed(approved):
        raise GatewayRejectionError(403, AiErrorCategory.SHARING_NOT_APPROVED)
    if (
        not isinstance(approved, ApprovedOutbound)
        or approved.provider != provider
        or approved.model != model
        or approved.content != prompt
    ):
        raise GatewayRejectionError(403, AiErrorCategory.SHARING_NOT_APPROVED)
    # Web tools belong to research: never anything else, and never research without.
    if approved.web_tools is not (action is AiAction.THREAT_RESEARCH):
        raise GatewayRejectionError(403, AiErrorCategory.SHARING_NOT_APPROVED)


#: Nonces of the approvals already used in this process (see the seals).
_spent: set[str] = set()


def _spend(approved: ApprovedOutbound) -> None:
    """An approval authorizes one send. No await: two callers cannot both pass."""
    if approved.nonce in _spent:
        raise GatewayRejectionError(403, AiErrorCategory.SHARING_NOT_APPROVED)
    _spent.add(approved.nonce)


# ── Admission, release, reconcile ──────────────────────────────────────────


def _actor_user_id(actor: Actor) -> uuid.UUID | None:
    if actor.type != ActorType.USER or actor.id is None:
        return None
    try:
        return uuid.UUID(actor.id)
    except ValueError:
        return None


async def _count(db: AsyncSession, *conditions: ColumnElement[bool]) -> int:
    return int(await db.scalar(select(func.count()).where(*conditions)) or 0)


async def _admit(
    db_factory: SessionContextFactory,
    *,
    actor: Actor,
    action: AiAction,
    provider: AiProvider,
    model: str,
    prompt: str,
    retry_of: uuid.UUID | None,
) -> _Admitted:
    from cti.models.ai import AiProviderConfig  # Avoid a models → services cycle.

    async with db_factory() as db:
        try:
            policy = await _locked_policy(db)
            config = await db.get(AiProviderConfig, provider)
            if config is None:
                raise GatewayRejectionError(409, AiErrorCategory.NOT_CONFIGURED)
            pricing = await read_pricing(db, provider, model)
            if pricing is None and policy.unpriced_model_policy != UnpricedModelPolicy.PERMIT:
                raise GatewayRejectionError(409, AiErrorCategory.MODEL_BLOCKED_UNPRICED)

            now, loop_time = _now(), asyncio.get_running_loop().time()
            active = await _count(
                db,
                AiUsageRecord.status == UsageStatus.RESERVED.value,
                AiUsageRecord.started_at > now - STALE_RESERVATION_AFTER,
            )
            if active >= policy.max_concurrent_requests:
                raise GatewayRejectionError(429, AiErrorCategory.CONCURRENCY_LIMIT)
            recent = await _count(db, AiUsageRecord.started_at > now - RATE_WINDOW)
            if recent >= policy.max_requests_per_minute:
                raise GatewayRejectionError(429, AiErrorCategory.LOCAL_RATE_LIMITED)

            limit = output_limit(action, policy.max_output_tokens)
            reserved = reservation_upper_bound(
                prompt,
                limit,
                pricing,
                web_search_usd=_web_search_usd(action, provider),
                reasoning_allowance=reasoning_allowance(provider),
            )
            if policy.monthly_budget_usd is not None:
                start, end = month_bounds(*current_month(now))
                committed = await committed_spend(db, start, end)
                if committed + (reserved or Decimal(0)) > Decimal(policy.monthly_budget_usd):
                    raise GatewayRejectionError(402, AiErrorCategory.BUDGET_EXCEEDED)

            record = AiUsageRecord(
                id=uuid.uuid4(),
                actor_user_id=_actor_user_id(actor),
                actor_label=None if actor.label is None else str(actor.label)[:255],
                action=action.value,
                provider=provider.value,
                model=model,
                status=UsageStatus.RESERVED.value,
                billable=Billable.UNKNOWN.value,
                started_at=now,
                usage_source=UsageSource.UNKNOWN.value,
                reserved_usd=reserved,
                cost_source=CostSource.UNKNOWN.value,
                retry_of=retry_of,
            )
            db.add(record)
            admitted = _Admitted(
                record_id=record.id,
                started_at=now,
                started_loop_time=loop_time,
                credentials_encrypted=config.credentials_encrypted,
                max_output_tokens=limit,
                pricing=pricing,
            )
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    return admitted


def _web_search_usd(action: AiAction, provider: AiProvider) -> Decimal | None:
    """The price of one search for an action that uses web tools, else None.

    Only providers listed in :data:`WEB_SEARCH_USD` have web tools here.
    """
    return WEB_SEARCH_USD.get(provider) if action is AiAction.THREAT_RESEARCH else None


async def _still_reserved(db_factory: SessionContextFactory, record_id: uuid.UUID) -> bool:
    async with db_factory() as db:
        status = await db.scalar(
            select(AiUsageRecord.__table__.c.status).where(
                AiUsageRecord.__table__.c.id == record_id
            )
        )
        await db.commit()
    return bool(status == UsageStatus.RESERVED.value)


async def _run_recheck(db_factory: SessionContextFactory, recheck: Recheck) -> None:
    failure: Exception | None = None
    async with db_factory() as db:
        try:
            await recheck(db)
        except Exception as exc:
            failure = exc
        await db.commit()  # It only reads: this ends its transaction either way.
    if failure is not None:
        raise failure


async def _release(db_factory: SessionContextFactory, record_id: uuid.UUID) -> None:
    """Delete a reservation that was never dispatched (guarded on ``reserved``)."""
    async with db_factory() as db:
        await db.execute(
            delete(AiUsageRecord).where(
                AiUsageRecord.id == record_id,
                AiUsageRecord.status == UsageStatus.RESERVED.value,
            )
        )
        await db.commit()


async def reconcile(
    db_factory: SessionContextFactory,
    record_id: uuid.UUID,
    *,
    status: UsageStatus,
    billable: Billable,
    usage: AdapterUsage | None,
    pricing: Pricing | None,
    latency_ms: int | None,
    error_category: AiErrorCategory | None,
    web_search_usd: Decimal | None = None,
) -> bool:
    """Settle a reservation. Returns False (and changes nothing) if it was
    already settled: a record is reconciled exactly once."""
    input_tokens = usage.input_tokens if usage is not None else None
    output_tokens = usage.output_tokens if usage is not None else None
    reported = input_tokens is not None or output_tokens is not None
    cost = estimate_cost(
        input_tokens,
        output_tokens,
        pricing,
        web=usage.web if usage is not None else None,
        web_search_usd=web_search_usd,
        cache_write_extra=usage.cache_write_extra if usage is not None else _ZERO,
    )
    async with db_factory() as db:
        result = await db.execute(
            update(AiUsageRecord)
            .where(
                AiUsageRecord.id == record_id,
                AiUsageRecord.status == UsageStatus.RESERVED.value,
            )
            .values(
                status=status.value,
                billable=billable.value,
                completed_at=_now(),
                latency_ms=latency_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                usage_source=(
                    UsageSource.PROVIDER_REPORTED.value if reported else UsageSource.UNKNOWN.value
                ),
                cost_usd=cost,
                cost_source=(
                    CostSource.ESTIMATED.value if cost is not None else CostSource.UNKNOWN.value
                ),
                error_category=error_category.value if error_category is not None else None,
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    settled = getattr(result, "rowcount", 0) == 1
    if not settled:
        logger.warning("AI usage record %s was already reconciled; ignored", record_id)
    return settled


def billable_for_error(exc: AiAdapterError) -> Billable:
    """``no`` only when the provider provably did no work; otherwise ``unknown``.

    Timeouts, network errors after send, 429 and 5xx may have been billed.
    """
    if not exc.sent or exc.status_code in _NOT_BILLABLE_STATUSES:
        return Billable.NO
    return Billable.UNKNOWN


# Strong references to reconcile/release tasks that outlive a cancelled caller.
_pending: set[asyncio.Task[Any]] = set()


async def _shielded(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run ``coro`` to completion even if the caller is cancelled meanwhile."""
    task = asyncio.ensure_future(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return await asyncio.shield(task)


async def _shielded_quietly(coro: Coroutine[Any, Any, Any]) -> None:
    """Like :func:`_shielded` on a path that is already raising: log, never mask."""
    try:
        await _shielded(coro)
    except asyncio.CancelledError:
        pass  # The task keeps running; the original exception propagates.
    except Exception as exc:
        logger.error("AI usage bookkeeping failed: %s", type(exc).__name__)


async def _release_soon(db_factory: SessionContextFactory, record_id: uuid.UUID) -> None:
    """Release, waiting only briefly: the database may be what is stuck."""
    with suppress(TimeoutError):
        async with asyncio.timeout(RELEASE_WAIT_SECONDS):
            await _shielded_quietly(_release(db_factory, record_id))


def _decrypt_api_key(credentials_encrypted: bytes) -> str:
    try:
        payload = decrypt_config(credentials_encrypted)
        api_key = payload["api_key"]
    except Exception:  # the encrypted payload must never escape through the error
        raise AiAdapterError(make_ai_error(AiErrorCategory.PROVIDER_ERROR), sent=False) from None
    if not isinstance(api_key, str) or not api_key:
        raise AiAdapterError(make_ai_error(AiErrorCategory.PROVIDER_ERROR), sent=False)
    return api_key


def _dispatch_timeout(action: AiAction) -> float:
    if action in {AiAction.THREAT_RESEARCH, AiAction.REPORT_WRITE}:
        return COMPLETION_TIMEOUT_SECONDS
    return REQUEST_TIMEOUT_SECONDS


# ── Entry point ────────────────────────────────────────────────────────────


async def run_inference(
    db_factory: SessionContextFactory,
    *,
    actor: Actor,
    action: AiAction,
    provider: AiProvider,
    model: str,
    prompt: str,
    approved: ApprovedOutbound | None,
    retry_of: uuid.UUID | None,
    adapter: AiProviderAdapter | None = None,
    before_dispatch: BeforeDispatch | None = None,
    recheck: Recheck | None = None,
) -> InferenceOutcome:
    """Admit, dispatch once, reconcile once. See the module docstring.

    ``adapter`` defaults to the registry's adapter for ``provider``.
    ``before_dispatch`` is awaited after admission and immediately before the
    provider is contacted (routes write the ``ai.request`` initiated audit
    event there); if it raises, the reservation is released and nothing is sent.
    The same happens, with :class:`PreDispatchTimeoutError`, when it has not
    returned within :data:`PRE_DISPATCH_SECONDS` of admission. It is cancelled
    then, so a hook whose write must not be lost has to finish that on its own.

    ``recheck`` is the last thing awaited before dispatch, within the same limit and
    in a session of its own. It re-reads what the approval was based on and raises
    if that changed: the reservation is released, nothing is sent and its exception
    propagates. Content is never sent without one.

    Raises :class:`GatewayRejectionError` when refused before dispatch.
    """
    require_approval(action, provider, model, prompt, approved)
    provider_adapter = adapter if adapter is not None else get_adapter(provider)
    web_tools = approved is not None and approved.web_tools
    if web_tools and not provider_adapter.supports_web_research(model):
        raise GatewayRejectionError(409, AiErrorCategory.WEB_RESEARCH_UNSUPPORTED)
    web_search_usd = _web_search_usd(action, provider)
    if approved is not None and action != AiAction.INFERENCE_TEST:
        if recheck is None:
            raise GatewayRejectionError(403, AiErrorCategory.SHARING_NOT_APPROVED)
        _spend(approved)
    admitted = await _admit(
        db_factory,
        actor=actor,
        action=action,
        provider=provider,
        model=model,
        prompt=prompt,
        retry_of=retry_of,
    )
    record_id = admitted.record_id

    # Not yet sent: any failure here releases the reservation.
    deadline = admitted.started_loop_time + PRE_DISPATCH_SECONDS
    limit = asyncio.timeout_at(deadline)
    try:
        if asyncio.get_running_loop().time() >= deadline:  # Admission itself was slow.
            raise PreDispatchTimeoutError
        async with limit:
            if before_dispatch is not None:
                await before_dispatch()
            api_key = _decrypt_api_key(admitted.credentials_encrypted)
            held = await _still_reserved(db_factory, record_id)
            if recheck is not None and held:
                await _run_recheck(db_factory, recheck)
        # No await from here to the provider call. ``expired`` also covers a hook
        # that swallowed the cancellation. Staleness is judged by the wall clock.
        if (
            not held
            or limit.expired()
            or _now() - admitted.started_at > timedelta(seconds=PRE_DISPATCH_SECONDS)
        ):
            raise PreDispatchTimeoutError
    except AiAdapterError as exc:
        await _shielded(_release(db_factory, record_id))
        return InferenceOutcome(ok=False, error=exc.error, latency_ms=None, record_id=None)
    except TimeoutError:
        await _release_soon(db_factory, record_id)
        if not limit.expired():  # The hook's own.
            raise
        raise PreDispatchTimeoutError from None
    except PreDispatchTimeoutError:
        await _release_soon(db_factory, record_id)
        raise
    except BaseException:
        await _shielded_quietly(_release(db_factory, record_id))
        raise

    def settle(
        status: UsageStatus,
        billable: Billable,
        usage: AdapterUsage | None,
        latency_ms: int | None,
        error_category: AiErrorCategory | None,
    ) -> Coroutine[Any, Any, bool]:
        return reconcile(
            db_factory,
            record_id,
            status=status,
            billable=billable,
            usage=usage,
            pricing=admitted.pricing,
            latency_ms=latency_ms,
            error_category=error_category,
            web_search_usd=web_search_usd,
        )

    # Adapter timeouts apply per network operation, so a slow response could
    # outlast them indefinitely. This bounds the whole dispatch.
    timeout = _dispatch_timeout(action)
    started = perf_counter()
    try:
        async with asyncio.timeout(timeout + DISPATCH_GRACE_SECONDS):
            if action == AiAction.INFERENCE_TEST:
                raw_usage = await provider_adapter.inference_test(
                    api_key, model, max_output_tokens=admitted.max_output_tokens
                )
            else:
                raw_usage = await provider_adapter.complete(
                    api_key,
                    model,
                    prompt,
                    admitted.max_output_tokens,
                    timeout=timeout,
                    options=CompletionOptions(web_tools=web_tools, effort=COMPLETION_EFFORT),
                )
    except TimeoutError:
        latency_ms = round((perf_counter() - started) * 1000)
        await _shielded(
            settle(UsageStatus.FAILED, Billable.UNKNOWN, None, latency_ms, AiErrorCategory.TIMEOUT)
        )
        return InferenceOutcome(
            ok=False,
            error=make_ai_error(AiErrorCategory.TIMEOUT),
            latency_ms=None,
            record_id=record_id,
        )
    except AiAdapterError as exc:
        latency_ms = round((perf_counter() - started) * 1000)
        await _shielded(
            settle(
                UsageStatus.FAILED, billable_for_error(exc), None, latency_ms, exc.error.category
            )
        )
        return InferenceOutcome(ok=False, error=exc.error, latency_ms=None, record_id=record_id)
    except asyncio.CancelledError:
        await _shielded_quietly(settle(UsageStatus.CANCELLED, Billable.UNKNOWN, None, None, None))
        raise
    except BaseException:
        await _shielded_quietly(
            settle(UsageStatus.FAILED, Billable.UNKNOWN, None, None, AiErrorCategory.PROVIDER_ERROR)
        )
        raise

    latency_ms = round((perf_counter() - started) * 1000)
    usage = raw_usage if isinstance(raw_usage, AdapterUsage) else AdapterUsage(None, None)
    await _shielded(settle(UsageStatus.SUCCEEDED, Billable.YES, usage, latency_ms, None))
    cost = estimate_cost(
        usage.input_tokens,
        usage.output_tokens,
        admitted.pricing,
        web=usage.web,
        web_search_usd=web_search_usd,
        cache_write_extra=usage.cache_write_extra,
    )
    reported = usage.input_tokens is not None or usage.output_tokens is not None
    return InferenceOutcome(
        ok=True,
        error=None,
        latency_ms=latency_ms,
        record_id=record_id,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        usage_source=UsageSource.PROVIDER_REPORTED if reported else UsageSource.UNKNOWN,
        cost_usd=cost,
        cost_source=CostSource.ESTIMATED if cost is not None else CostSource.UNKNOWN,
        text=usage.text,
        truncated=usage.truncated,
        incomplete=usage.incomplete,
        stop_reason=usage.stop_reason,
        web=usage.web,
        seal=(
            seal_outcome(
                approved,
                record_id=record_id,
                text=usage.text,
                truncated=usage.truncated,
                incomplete=usage.incomplete,
                web=usage.web,
            )
            if approved is not None and action != AiAction.INFERENCE_TEST
            else None
        ),
    )
