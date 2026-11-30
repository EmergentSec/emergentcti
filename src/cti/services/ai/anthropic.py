from __future__ import annotations

from decimal import Decimal
from typing import Any

from cti.schemas.ai import AiErrorCategory, AiModel
from cti.services.ai.anthropic_web import WEB_TOOLS, read_web_answer
from cti.services.ai.base import (
    COMPLETION_TIMEOUT_SECONDS,
    AdapterUsage,
    AiAdapterError,
    AiProviderAdapter,
    CompletionOptions,
    extract_completion_text,
    make_ai_error,
    parse_json,
    parse_token_count,
    parse_usage,
    sorted_models,
)

#: Models documented for output_config.effort; any other answers it with a 400.
#: platform.claude.com/docs/en/build-with-claude/effort (2026-11-30)
EFFORT_MODELS = frozenset(
    {
        "claude-fable-5-2",
        "claude-mythos-5-2",
        "claude-fable-5-1",
        "claude-mythos-5-1",
        "claude-fable-5",
        "claude-mythos-5",
        "claude-mythos-preview",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-sonnet-5-5",
        "claude-sonnet-5",
        "claude-haiku-5-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-sonnet-4-6",
        "claude-opus-4-5-20251101",
    }
)
#: Models documented for both web_search_20250305 and web_fetch_20250910
#: (the two tool pages, 2026-11-30).
WEB_MODELS = EFFORT_MODELS | {"claude-haiku-4-5-20251001", "claude-sonnet-4-5-20250929"}

_TRUNCATED = ("max_tokens", "model_context_window_exceeded")
_STOP_REASONS = frozenset(
    {"end_turn", "stop_sequence", "tool_use", "pause_turn", "refusal", *_TRUNCATED}
)
_INCOMPLETE = {
    "pause_turn": AiErrorCategory.RESEARCH_INCOMPLETE,
    "refusal": AiErrorCategory.MODEL_REFUSED,
}


class AnthropicAdapter(AiProviderAdapter):
    _BASE_URL = "https://api.anthropic.com/v1"
    # The Messages API requires ``max_tokens`` (it has no other name).
    _MAX_TOKENS_FIELD = "max_tokens"

    def _is_truncated(self, payload: dict[str, object]) -> bool:
        # A tuple, not a set: an unexpected list or object must not raise.
        return payload.get("stop_reason") in _TRUNCATED

    def supports_web_research(self, model: str) -> bool:
        return model in WEB_MODELS

    @staticmethod
    def _headers(api_key: str) -> dict[str, str]:
        return {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }

    async def list_models(self, api_key: str) -> list[AiModel]:
        response = await self._request(
            "GET",
            f"{self._BASE_URL}/models",
            headers=self._headers(api_key),
            params={"limit": 1000},
        )
        payload = parse_json(response)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise AiAdapterError(make_ai_error(AiErrorCategory.PROVIDER_ERROR))

        models: list[AiModel] = []
        for item in payload["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            model_id = item["id"]
            name = item.get("display_name")
            models.append(AiModel(id=model_id, name=name if isinstance(name, str) else model_id))
        return sorted_models(models)

    async def complete(
        self,
        api_key: str,
        model: str,
        prompt: str,
        max_output_tokens: int,
        *,
        timeout: float = COMPLETION_TIMEOUT_SECONDS,
        options: CompletionOptions | None = None,
    ) -> AdapterUsage:
        if options is None:
            return await self._post_message(
                f"{self._BASE_URL}/messages",
                headers=self._headers(api_key),
                model=model,
                prompt=prompt,
                max_output_tokens=max_output_tokens,
                input_field="input_tokens",
                output_field="output_tokens",
                timeout=timeout,
            )
        self._require_web_support(model, options)
        extra: dict[str, Any] = {}
        if options.effort is not None and model in EFFORT_MODELS:
            extra["output_config"] = {"effort": options.effort}
        if options.web_tools:
            extra["tools"] = [dict(tool) for tool in WEB_TOOLS]
        payload = await self._post_payload(
            f"{self._BASE_URL}/messages",
            headers=self._headers(api_key),
            model=model,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            timeout=timeout,
            extra=extra,
        )
        return self._read(payload, web=options.web_tools)

    def _read(self, payload: dict[str, object], *, web: bool) -> AdapterUsage:
        usage = parse_usage(payload, "input_tokens", "output_tokens")
        input_tokens = _all_input_tokens(payload, usage.input_tokens)
        extra = _cache_write_extra(payload)
        raw = payload.get("stop_reason")
        stop = raw if isinstance(raw, str) and raw in _STOP_REASONS else "other"
        truncated = self._is_truncated(payload)
        incomplete = None
        if not truncated and stop != "end_turn":
            incomplete = _INCOMPLETE.get(stop, AiErrorCategory.PROVIDER_ERROR)
        if not web:
            return AdapterUsage(
                input_tokens,
                usage.output_tokens,
                text=extract_completion_text(payload),
                truncated=truncated,
                incomplete=incomplete,
                stop_reason=stop,
                cache_write_extra=extra,
            )
        text, activity = read_web_answer(payload)
        if not truncated and incomplete is None and not activity.retrieved:
            incomplete = AiErrorCategory.RESEARCH_NOT_PERFORMED
        return AdapterUsage(
            input_tokens,
            usage.output_tokens,
            text=text,
            truncated=truncated,
            incomplete=incomplete,
            stop_reason=stop,
            web=activity,
            cache_write_extra=extra,
        )


def _all_input_tokens(payload: dict[str, object], uncached: int | None) -> int | None:
    """``input_tokens`` leaves out cached input, which the search loop may use."""
    reported = payload.get("usage")
    total = uncached
    for name in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        value = reported.get(name) if isinstance(reported, dict) else None
        if value is None:
            continue
        count = parse_token_count(value)
        total = None if total is None or count is None else total + count
    return total


def _cache_write_extra(payload: dict[str, object]) -> Decimal:
    """A 5-minute cache write costs 1.25x input and a 1-hour one 2x.

    platform.claude.com/docs/en/about-claude/pricing (2026-11-30). A write whose
    duration is not reported counts as the dearer one.
    """
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return Decimal(0)
    writes = parse_token_count(usage.get("cache_creation_input_tokens")) or 0
    breakdown = usage.get("cache_creation")
    five = (
        parse_token_count(breakdown.get("ephemeral_5m_input_tokens"))
        if isinstance(breakdown, dict)
        else None
    )
    if five is None or five > writes:
        five = 0
    return Decimal("0.25") * five + (writes - five)
