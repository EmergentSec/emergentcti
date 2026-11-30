"""Default prices: dated, sourced, exact and never understating (#44)."""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from typing import Any

import pytest

from cti.models.ai import AiProvider
from cti.services.ai import gateway, pricing_catalog
from cti.services.ai.anthropic import EFFORT_MODELS
from cti.services.ai.pricing_catalog import CATALOG, DefaultPrice, LongContext, check_entry

A, OA, X, R = AiProvider.ANTHROPIC, AiProvider.OPENAI, AiProvider.XAI, AiProvider.OPENROUTER
GOOD = DefaultPrice(
    Decimal("2"), Decimal("10"), as_of="2026-11-30", source_url="https://platform.claude.com/x"
)


@pytest.mark.parametrize("key", CATALOG, ids=lambda key: f"{key[0].value}/{key[1]}")
def test_every_entry_is_dated_and_sourced(key: tuple[AiProvider, str]) -> None:
    check_entry(key, CATALOG[key])


@pytest.mark.parametrize(
    "change",
    [
        {"as_of": ""},
        {"as_of": "30 Nov 2026"},
        {"as_of": "2026-13-01"},
        {"as_of": "2026-1-1"},
        {"as_of": "20261130"},
        {"as_of": None},
        {"source_url": ""},
        {"source_url": None},
        {"source_url": "http://platform.claude.com/x"},
        {"source_url": "https://prices.example/x"},
        {"source_url": "https://platform.claude.com.evil.example/x"},
        {"input": Decimal("0")},
        {"output": Decimal("-1")},
        {"input": Decimal("NaN")},
        {"input": 2.0},
        {"long_context": LongContext(0, Decimal("4"), Decimal("20"))},
        {"long_context": LongContext(1000, Decimal("1"), Decimal("20"))},
        {"long_context": LongContext(1000, Decimal("4"), Decimal("5"))},
        {"cache_write": Decimal("1")},
    ],
)
def test_a_malformed_entry_is_refused(change: dict[str, Any]) -> None:
    check_entry((A, "claude-x"), GOOD)
    with pytest.raises(ValueError):
        check_entry((A, "claude-x"), dataclasses.replace(GOOD, **change))


def test_a_source_belongs_to_its_provider() -> None:
    with pytest.raises(ValueError):
        check_entry((OA, "gpt-x"), GOOD)
    with pytest.raises(ValueError):
        check_entry((R, "anthropic/claude-x"), GOOD)


@pytest.mark.parametrize(
    ("provider", "model", "price"),
    [
        (A, "claude-sonnet-5", ("2", "10")),
        (A, "claude-opus-5", ("5", "25")),
        (A, "claude-opus-5-5", ("4", "20")),
        (A, "claude-fable-5-2", ("8", "40")),
        (A, "claude-haiku-4-5", ("1", "5")),
        (A, "claude-haiku-4-5-20251001", ("1", "5")),
        (OA, "gpt-6.2-sol", ("2", "10")),
        (OA, "gpt-5.4-2026-03-05", ("2.5", "15")),
        (OA, "gpt-4o", ("2.5", "10")),
        (X, "grok-4.7", ("2", "6")),
        (X, "grok-4.7-latest", ("2", "6")),
    ],
)
def test_published_prices(provider: AiProvider, model: str, price: tuple[str, str]) -> None:
    found = pricing_catalog.default_price(provider, model)
    assert found is not None
    assert (found.input, found.output) == (Decimal(price[0]), Decimal(price[1]))


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        (A, "claude-sonnet-5-20260101"),
        (A, "claude-sonnet-5-9"),
        (A, "Claude-Sonnet-5"),
        (A, "claude-sonnet"),
        (A, "claude-mythos-preview"),  # No published price.
        (A, "claude-opus-4-1"),  # Retired on the Claude API.
        (OA, "claude-sonnet-5"),
        (OA, "gpt-5.6-sol"),  # Promotion ends; the later price is not published.
        (OA, "gpt-4o-2024-05-13"),
        (OA, "gpt-5-pro"),  # Not served by the chat endpoint.
        (OA, "gpt-6"),
        (X, "grok-4"),
        (X, "grok-build-latest"),
        (R, "anthropic/claude-sonnet-5"),
        (R, "openai/gpt-5"),
        (A, ""),
    ],
)
def test_what_cannot_be_verified_is_unpriced(provider: AiProvider, model: str) -> None:
    assert pricing_catalog.default_price(provider, model) is None


def test_every_model_that_takes_effort_but_the_preview_is_priced() -> None:
    unpriced = {m for m in EFFORT_MODELS if pricing_catalog.default_price(A, m) is None}
    assert unpriced == {"claude-mythos-preview"}


# ── Tiers and cache writes ─────────────────────────────────────────────────


def pricing(provider: AiProvider, model: str) -> gateway.Pricing:
    default = pricing_catalog.default_price(provider, model)
    assert default is not None
    return gateway.default_pricing(default)


@pytest.mark.parametrize(
    ("provider", "model", "tokens", "rates"),
    [
        (A, "claude-haiku-5-5", 99_999, ("0.10", "0.50")),
        (A, "claude-haiku-5-5", 100_000, ("0.50", "2.50")),
        (A, "claude-sonnet-5", 900_000, ("2", "10")),
        (OA, "gpt-5.4", 271_999, ("2.5", "15")),
        (OA, "gpt-5.4", 272_000, ("5", "22.5")),
        (OA, "gpt-6.2-sol", 1_000, ("2.5", "10")),  # Every input token may be a cache write.
        (OA, "gpt-6.2-sol", 300_000, ("5", "15")),
        (X, "grok-4.7", 199_999, ("2", "6")),
        (X, "grok-4.7", 200_000, ("4", "12")),
    ],
)
def test_the_rates_of_a_whole_request(
    provider: AiProvider, model: str, tokens: int, rates: tuple[str, str]
) -> None:
    assert pricing(provider, model).rates(tokens) == (Decimal(rates[0]), Decimal(rates[1]))


def test_openai_models_with_write_prices_are_estimated_at_them() -> None:
    writes = {m for (p, m), price in CATALOG.items() if p == OA and price.cache_write is not None}
    assert "gpt-6-luna" in writes and "gpt-5.5" not in writes
    for model in writes:
        price = CATALOG[(OA, model)]
        assert price.cache_write == price.input * Decimal("1.25")


def test_the_reservation_uses_the_tier_its_bound_reaches() -> None:
    haiku = pricing(A, "claude-haiku-5-5")
    short = gateway.reservation_upper_bound("x" * 1000, 1000, haiku)
    assert short == Decimal("0.000607")  # 1,064 x $0.10 + 1,000 x $0.50, rounded up.
    long = gateway.reservation_upper_bound("x" * 100_000, 1000, haiku)
    assert long == Decimal("0.052532")  # 100,064 x $0.50 + 1,000 x $2.50
    # The web allowance alone reaches the tier.
    web = gateway.reservation_upper_bound("x", 1000, haiku, web_search_usd=Decimal(0))
    assert web == Decimal("0.077533")  # 150,065 x $0.50 + 1,000 x $2.50, rounded up.


def test_settlement_uses_the_tier_the_reported_input_reached() -> None:
    haiku = pricing(A, "claude-haiku-5-5")
    assert gateway.estimate_cost(99_999, 1000, haiku) == Decimal("0.010500")
    assert gateway.estimate_cost(100_000, 1000, haiku) == Decimal("0.052500")


def test_cache_writes_cost_extra() -> None:
    sonnet = pricing(A, "claude-sonnet-5")
    plain = gateway.estimate_cost(10_000, 0, sonnet)
    extra = gateway.estimate_cost(10_000, 0, sonnet, cache_write_extra=Decimal(2_000))
    assert (plain, extra) == (Decimal("0.020000"), Decimal("0.024000"))


def test_an_xai_reservation_allows_for_reasoning() -> None:
    grok = pricing(X, "grok-4.7")
    bare = gateway.reservation_upper_bound("x", 1000, grok)
    allowed = gateway.reservation_upper_bound(
        "x", 1000, grok, reasoning_allowance=gateway.reasoning_allowance(X)
    )
    assert allowed is not None and bare is not None
    assert allowed - bare == Decimal("0.192000")  # 32,000 x $6
    assert gateway.reasoning_allowance(A) == gateway.reasoning_allowance(OA) == 0


# ── The budget, with the live models ───────────────────────────────────────


@pytest.mark.parametrize(
    ("limit", "research", "writer"),
    [(11_500, "0.481128", "0.437820"), (16_000, "0.526128", "0.550320")],
)
def test_ten_dollars_covers_many_reports(limit: int, research: str, writer: str) -> None:
    """An 8,000-byte research prompt and a 30,000-byte writer prompt."""
    reserved = (
        gateway.reservation_upper_bound(
            "x" * 8_000,
            limit,
            pricing(A, "claude-sonnet-5"),
            web_search_usd=gateway.WEB_SEARCH_USD[A],
        ),
        gateway.reservation_upper_bound("x" * 30_000, limit, pricing(A, "claude-opus-5")),
    )
    assert reserved == (Decimal(research), Decimal(writer))
    assert sum(r for r in reserved if r is not None) * 9 < 10
