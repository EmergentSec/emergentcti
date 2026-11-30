"""Standard API prices per exact model id, from each provider's own pages.

USD per million tokens. An admin's price always wins; see "Default prices" in
``docs/superpowers/specs/2026-11-02-ai-usage-guardrails.md``, which also lists
what is left out and why. A price that could not be verified is not here: an
unlisted model is unpriced, never guessed. To update, read the pages again,
change the numbers and the date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from cti.models.ai import AiProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The hosts each provider publishes its prices on.
OFFICIAL_HOSTS: dict[AiProvider, str] = {
    AiProvider.ANTHROPIC: "platform.claude.com",
    AiProvider.OPENAI: "developers.openai.com",
    AiProvider.XAI: "docs.x.ai",
}


@dataclass(frozen=True, slots=True)
class LongContext:
    """Prices of a whole request whose prompt has at least ``above_tokens``."""

    above_tokens: int
    input: Decimal
    output: Decimal


@dataclass(frozen=True, slots=True)
class DefaultPrice:
    input: Decimal
    output: Decimal
    as_of: str
    source_url: str
    long_context: LongContext | None = None
    #: Where the provider bills automatic cache writes above the input price and
    #: the endpoint used does not report them apart: every input token may be one.
    cache_write: Decimal | None = None


def check_entry(key: tuple[AiProvider, str], price: DefaultPrice) -> None:
    """Raise ``ValueError`` unless ``price`` is dated, sourced and plausible."""
    provider, model = key
    if not model:
        raise ValueError("An entry needs a model id")
    try:
        dated = date.fromisoformat(price.as_of).isoformat() == price.as_of
    except (TypeError, ValueError):
        dated = False
    if not dated:
        raise ValueError(f"{model}: as_of must be YYYY-MM-DD")
    source = urlsplit(price.source_url or "")
    if source.scheme != "https" or source.netloc != OFFICIAL_HOSTS.get(provider):
        raise ValueError(f"{model}: source_url must be the provider's own page")
    amounts = [price.input, price.output]
    if price.long_context is not None:
        amounts += [price.long_context.input, price.long_context.output]
    if price.cache_write is not None:
        amounts.append(price.cache_write)
    if not all(isinstance(a, Decimal) and a.is_finite() and a > 0 for a in amounts):
        raise ValueError(f"{model}: prices must be positive decimals")
    long = price.long_context
    if long is not None and (
        long.above_tokens <= 0 or long.input < price.input or long.output < price.output
    ):
        raise ValueError(f"{model}: the long-context tier must not be cheaper")
    if price.cache_write is not None and price.cache_write < price.input:
        raise ValueError(f"{model}: a cache write must not be cheaper than input")


def _d(value: str) -> Decimal:
    return Decimal(value)


# ── Anthropic ──────────────────────────────────────────────────────────────

_ANTHROPIC_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
_ANTHROPIC_DATE = "2026-11-30"
#: Ids and aliases: platform.claude.com/docs/en/models/overview and the model pages.
_ANTHROPIC: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("8", "40", ("claude-fable-5-2", "claude-mythos-5-2")),
    (
        "10",
        "50",
        ("claude-fable-5-1", "claude-mythos-5-1", "claude-fable-5", "claude-mythos-5"),
    ),
    ("4", "20", ("claude-opus-5-5",)),
    (
        "5",
        "25",
        (
            "claude-opus-5",
            "claude-opus-4-8",
            "claude-opus-4-7",
            "claude-opus-4-6",
            "claude-opus-4-5",
            "claude-opus-4-5-20251101",
        ),
    ),
    ("2", "10", ("claude-sonnet-5-5", "claude-sonnet-5")),
    ("3", "15", ("claude-sonnet-4-6", "claude-sonnet-4-5", "claude-sonnet-4-5-20250929")),
    ("1", "5", ("claude-haiku-4-5", "claude-haiku-4-5-20251001")),
)


def _anthropic() -> Iterator[tuple[str, DefaultPrice]]:
    for input_price, output_price, models in _ANTHROPIC:
        for model in models:
            yield (
                model,
                DefaultPrice(_d(input_price), _d(output_price), _ANTHROPIC_DATE, _ANTHROPIC_URL),
            )
    yield (
        "claude-haiku-5-5",
        DefaultPrice(
            _d("0.10"),
            _d("0.50"),
            _ANTHROPIC_DATE,
            _ANTHROPIC_URL,
            long_context=LongContext(100_000, _d("0.50"), _d("2.50")),
        ),
    )


# ── OpenAI ─────────────────────────────────────────────────────────────────

_OPENAI_URL = "https://developers.openai.com/api/docs/pricing"
_OPENAI_DATE = "2026-11-30"
_OPENAI_LONG = 272_000
#: Standard tier: id, input, output, long input, long output, 30-minute cache write.
_OPENAI_TIERED: tuple[tuple[str, str, str, str, str, str | None], ...] = (
    ("gpt-6.2-astra", "8", "40", "16", "60", "10"),
    ("gpt-6.2-sol", "2", "10", "4", "15", "2.5"),
    ("gpt-6-astra", "10", "50", "20", "75", "12.5"),
    ("gpt-6.1-sol", "2", "10", "4", "15", "2.5"),
    ("gpt-6.1-terra", "1", "5", "2", "7.5", "1.25"),
    ("gpt-6-luna", "0.1", "0.5", "0.2", "0.75", "0.125"),
    ("gpt-6-sol", "2", "10", "4", "15", "2.5"),
    ("gpt-5.6-terra", "2", "12", "4", "18", "2.5"),
    ("gpt-5.6-luna", "0.2", "1.2", "0.4", "1.8", "0.25"),
    ("gpt-5.5", "5", "30", "10", "45", None),
    ("gpt-5.5-2026-04-23", "5", "30", "10", "45", None),
    ("gpt-5.4", "2.5", "15", "5", "22.5", None),
    ("gpt-5.4-2026-03-05", "2.5", "15", "5", "22.5", None),
)
#: Flat: input, output, the id and its default snapshot (the model's own page).
_OPENAI_FLAT: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("0.75", "4.5", ("gpt-5.4-mini", "gpt-5.4-mini-2026-03-17")),
    ("0.2", "1.25", ("gpt-5.4-nano", "gpt-5.4-nano-2026-03-17")),
    ("1.75", "14", ("gpt-5.2", "gpt-5.2-2025-12-11")),
    ("1.25", "10", ("gpt-5.1", "gpt-5.1-2025-11-13", "gpt-5", "gpt-5-2025-08-07")),
    ("0.25", "2", ("gpt-5-mini", "gpt-5-mini-2025-08-07")),
    ("0.05", "0.4", ("gpt-5-nano", "gpt-5-nano-2025-08-07")),
    ("2", "8", ("gpt-4.1", "gpt-4.1-2025-04-14", "o3", "o3-2025-04-16")),
    ("0.4", "1.6", ("gpt-4.1-mini", "gpt-4.1-mini-2025-04-14")),
    ("2.5", "10", ("gpt-4o", "gpt-4o-2024-08-06")),
    ("0.15", "0.6", ("gpt-4o-mini", "gpt-4o-mini-2024-07-18")),
)


def _openai() -> Iterator[tuple[str, DefaultPrice]]:
    for model, input_price, output_price, long_input, long_output, write in _OPENAI_TIERED:
        yield (
            model,
            DefaultPrice(
                _d(input_price),
                _d(output_price),
                _OPENAI_DATE,
                _OPENAI_URL,
                long_context=LongContext(_OPENAI_LONG, _d(long_input), _d(long_output)),
                cache_write=None if write is None else _d(write),
            ),
        )
    for input_price, output_price, models in _OPENAI_FLAT:
        for model in models:
            yield (
                model,
                DefaultPrice(_d(input_price), _d(output_price), _OPENAI_DATE, _OPENAI_URL),
            )


# ── xAI ────────────────────────────────────────────────────────────────────

_XAI_URL = "https://docs.x.ai/developers/pricing"
_XAI_DATE = "2026-11-30"
_XAI_LONG = 200_000
#: Aliases from each model's page; not ones that name no version.
_XAI: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    (
        "2",
        "6",
        "4",
        "12",
        (
            "grok-4.7",
            "grok-4.7-latest",
            "grok-4.6",
            "grok-4.6-latest",
            "grok-4.5",
            "grok-4.5-latest",
        ),
    ),
    (
        "1.25",
        "2.5",
        "2.5",
        "5",
        (
            "grok-4.3",
            "grok-4.3-latest",
            "grok-4.20",
            "grok-4.20-0309",
            "grok-4.20-0309-reasoning",
            "grok-4.20-reasoning",
            "grok-4.20-reasoning-latest",
            "grok-4.20-0309-non-reasoning",
            "grok-4.20-non-reasoning",
            "grok-4.20-non-reasoning-latest",
            "grok-4.20-multi-agent-0309",
            "grok-4.20-multi-agent",
            "grok-4.20-multi-agent-latest",
        ),
    ),
)


def _xai() -> Iterator[tuple[str, DefaultPrice]]:
    for input_price, output_price, long_input, long_output, models in _XAI:
        for model in models:
            yield (
                model,
                DefaultPrice(
                    _d(input_price),
                    _d(output_price),
                    _XAI_DATE,
                    _XAI_URL,
                    long_context=LongContext(_XAI_LONG, _d(long_input), _d(long_output)),
                ),
            )


CATALOG: dict[tuple[AiProvider, str], DefaultPrice] = {
    (provider, model): price
    for provider, entries in (
        (AiProvider.ANTHROPIC, _anthropic()),
        (AiProvider.OPENAI, _openai()),
        (AiProvider.XAI, _xai()),
    )
    for model, price in entries
}


def default_price(provider: AiProvider, model: str) -> DefaultPrice | None:
    """The published price of exactly this model id, or None."""
    return CATALOG.get((provider, model))
