from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from cti.schemas.ai import AiError, AiErrorCategory, AiModel

REQUEST_TIMEOUT_SECONDS = 10.0
#: Longer timeout for research / report-writing completions.
#: 16,000 output tokens, the default limit, took about 239 s at the observed rate.
COMPLETION_TIMEOUT_SECONDS = 300.0
INFERENCE_PROMPT = "Reply with the single word: OK"
#: Max output tokens sent by a direct ``inference_test`` call. The gateway always
#: passes the usage policy's ``max_output_tokens`` instead.
DEFAULT_INFERENCE_MAX_OUTPUT_TOKENS = 16
#: Token counts above this are treated as garbage, not usage.
_MAX_REPORTED_TOKENS = 1_000_000_000

_ERROR_MESSAGES: dict[AiErrorCategory, str] = {
    AiErrorCategory.INVALID_CREDENTIALS: "The provider rejected the API key.",
    AiErrorCategory.PERMISSION_DENIED: ("The API key does not have permission for this operation."),
    AiErrorCategory.RATE_LIMITED: "The provider rate limit was reached. Try again later.",
    AiErrorCategory.INSUFFICIENT_QUOTA: (
        "The provider account has insufficient quota or billing capacity."
    ),
    AiErrorCategory.MODEL_UNAVAILABLE: "The requested model is unavailable.",
    AiErrorCategory.TIMEOUT: "The provider request timed out.",
    AiErrorCategory.NETWORK_ERROR: "The provider could not be reached.",
    AiErrorCategory.PROVIDER_ERROR: "The provider returned an unexpected response.",
    AiErrorCategory.NOT_CONFIGURED: "The provider is not configured.",
    AiErrorCategory.BUDGET_EXCEEDED: (
        "The local monthly AI budget would be exceeded. Budgets are local estimates, "
        "not a provider billing limit."
    ),
    AiErrorCategory.CONCURRENCY_LIMIT: (
        "Too many AI requests are already in progress. Try again shortly."
    ),
    AiErrorCategory.LOCAL_RATE_LIMITED: (
        "The local AI request rate limit was reached. Try again in a minute."
    ),
    AiErrorCategory.MODEL_BLOCKED_UNPRICED: (
        "This model has no known price and the usage policy blocks unpriced models."
    ),
    AiErrorCategory.SHARING_FORBIDDEN: (
        "Sharing this content with an external AI provider is not allowed."
    ),
    AiErrorCategory.SHARING_NOT_APPROVED: (
        "The content to send was not approved for this provider and model."
    ),
    AiErrorCategory.WEB_RESEARCH_UNSUPPORTED: (
        "The research model cannot search the web, so nothing was sent offline. Choose an "
        "Anthropic model with web search, such as claude-sonnet-5, as the research model, and "
        "allow web search and web fetch for the organisation in the Claude Console."
    ),
    AiErrorCategory.WEB_RESEARCH_RESTRICTED: (
        "This item is TLP:GREEN. Web research sends queries and page requests derived from it "
        "to a search service and to websites outside its community, so only TLP:CLEAR items "
        "can be researched."
    ),
    AiErrorCategory.RESEARCH_NOT_PERFORMED: (
        "The research model retrieved nothing from the web, so no report was saved."
    ),
    AiErrorCategory.RESEARCH_INCOMPLETE: (
        "The provider paused the research before it was finished, so no report was saved."
    ),
    AiErrorCategory.MODEL_REFUSED: "The model declined this request, so no report was saved.",
}


def make_ai_error(
    category: AiErrorCategory,
    *,
    status_code: int | None = None,
) -> AiError:
    message = _ERROR_MESSAGES[category]
    if status_code is not None:
        message = f"{message} (HTTP {status_code})"
    return AiError(category=category, message=message)


def category_for_http_status(
    status_code: int,
    *,
    quota_or_billing_error: bool = False,
) -> AiErrorCategory:
    if quota_or_billing_error or status_code == 402:
        return AiErrorCategory.INSUFFICIENT_QUOTA
    if status_code == 401:
        return AiErrorCategory.INVALID_CREDENTIALS
    if status_code == 403:
        return AiErrorCategory.PERMISSION_DENIED
    if status_code == 404:
        return AiErrorCategory.MODEL_UNAVAILABLE
    if status_code == 429:
        return AiErrorCategory.RATE_LIMITED
    return AiErrorCategory.PROVIDER_ERROR


#: The documentation describes this 400 but does not quote its text.
_TOOL_DISABLED = re.compile(r"web[ _](?:search|fetch)\b.{0,60}\bnot enabled", re.I | re.S)


def _web_tool_disabled(response: httpx.Response) -> bool:
    return response.status_code == 400 and bool(_TOOL_DISABLED.search(response.text[:8192]))


def _response_mentions_quota(response: httpx.Response) -> bool:
    # The body is inspected only for categorisation. It is never returned or logged.
    body = response.text[:8192].casefold()
    return any(
        marker in body
        for marker in ("quota", "billing", "insufficient_funds", "insufficient funds", "credits")
    )


class AiAdapterError(Exception):
    """A provider call failed. Never carries provider text beyond the fixed message.

    ``status_code`` is the provider's HTTP status when one was received.
    ``sent`` is False only when the request provably never left the process
    (connection refused, invalid header); accounting treats every other
    failure as possibly billable.
    """

    def __init__(
        self,
        error: AiError,
        *,
        status_code: int | None = None,
        sent: bool = True,
    ) -> None:
        super().__init__(error.category.value)
        self.error = error
        self.status_code = status_code
        self.sent = sent


@dataclass(frozen=True, slots=True)
class CompletionOptions:
    """What a content-bearing call may use beyond the prompt.

    Only the gateway sets ``web_tools``, from a sealed approval.
    """

    web_tools: bool = False
    #: Sent only to models documented to accept it.
    effort: str | None = None


@dataclass(frozen=True, slots=True)
class WebActivity:
    """What the provider's web tools did: counts, codes and URLs, never text."""

    #: Searches and fetches that returned a result (a search's may be empty).
    searches: int
    fetches: int
    #: Whether anything usable came back.
    retrieved: bool
    tool_errors: tuple[str, ...]
    #: Fetched pages, then cited search results: checked http(s) URLs.
    sources: tuple[str, ...]
    #: Provider-reported; ``None`` means it did not say.
    billed_searches: int | None


@dataclass(frozen=True, slots=True)
class AdapterUsage:
    """Provider-reported token usage. ``None`` means the provider did not say.

    ``text`` is the completion body when the adapter extracted one. Inference
    tests may leave it ``None``; the gateway never persists it.

    ``truncated`` is True only when the provider reported that generation stopped
    at a length limit (output tokens or context window). False does not mean the
    text is complete: it does not cover a content filter (``content_filter``), a
    refusal, a paused turn, tool calls, a provider error mid-generation, or a
    missing or unrecognized stop signal. ``incomplete`` covers those where the
    adapter reads them (Anthropic, for calls with :class:`CompletionOptions`).
    """

    input_tokens: int | None
    output_tokens: int | None
    text: str | None = None
    truncated: bool = False
    incomplete: AiErrorCategory | None = None
    #: A known stop reason or "other"; never provider free text.
    stop_reason: str | None = None
    web: WebActivity | None = None
    #: What reported cache writes cost beyond input, in input-token equivalents.
    cache_write_extra: Decimal = Decimal(0)


def parse_token_count(value: object) -> int | None:
    # bool is an int subclass; a float, string or negative number is garbage.
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > _MAX_REPORTED_TOKENS:
        return None
    return value


def parse_usage(payload: object, input_field: str, output_field: str) -> AdapterUsage:
    """Read ``payload["usage"]``; anything missing or invalid becomes None."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return AdapterUsage(input_tokens=None, output_tokens=None)
    return AdapterUsage(
        input_tokens=parse_token_count(usage.get(input_field)),
        output_tokens=parse_token_count(usage.get(output_field)),
    )


def _raise_for_provider_status(response: httpx.Response) -> None:
    if 200 <= response.status_code < 300:
        return
    category = (
        AiErrorCategory.WEB_RESEARCH_UNSUPPORTED
        if _web_tool_disabled(response)
        else category_for_http_status(
            response.status_code,
            quota_or_billing_error=_response_mentions_quota(response),
        )
    )
    raise AiAdapterError(
        make_ai_error(category, status_code=response.status_code),
        status_code=response.status_code,
    )


def parse_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except (ValueError, TypeError):
        raise AiAdapterError(
            make_ai_error(AiErrorCategory.PROVIDER_ERROR), status_code=response.status_code
        ) from None


class AiProviderAdapter(ABC):
    _BASE_URL: str = ""
    #: The request-body field that caps generated tokens. Chat-completions
    #: providers that deprecate ``max_tokens`` override this.
    _MAX_TOKENS_FIELD: str = "max_tokens"

    def _is_truncated(self, payload: dict[str, object]) -> bool:
        """Read the OpenAI-style finish signal; Anthropic overrides this."""
        choices = payload.get("choices")
        return (
            isinstance(choices, list)
            and bool(choices)
            and isinstance(choices[0], dict)
            and choices[0].get("finish_reason") == "length"
        )

    def _read_usage(
        self, payload: dict[str, object], input_field: str, output_field: str
    ) -> AdapterUsage:
        """Billed token counts; xAI overrides this."""
        return parse_usage(payload, input_field, output_field)

    @property
    def host(self) -> str:
        """The provider API host requests go to (shown before an inference is sent)."""
        return httpx.URL(self._BASE_URL).host

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, object] | None = None,
        json: dict[str, object] | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json,
                )
        except httpx.ConnectTimeout:
            raise AiAdapterError(make_ai_error(AiErrorCategory.TIMEOUT), sent=False) from None
        except httpx.TimeoutException:
            raise AiAdapterError(make_ai_error(AiErrorCategory.TIMEOUT)) from None
        except (httpx.ConnectError, httpx.UnsupportedProtocol, UnicodeError):
            # Never reached the provider: no connection, or a header that could
            # not be encoded (raised before anything is written).
            raise AiAdapterError(make_ai_error(AiErrorCategory.NETWORK_ERROR), sent=False) from None
        except Exception:
            raise AiAdapterError(make_ai_error(AiErrorCategory.NETWORK_ERROR)) from None
        _raise_for_provider_status(response)
        return response

    @abstractmethod
    async def list_models(self, api_key: str) -> list[AiModel]:
        """Return the provider's available text-generation models."""

    async def check(self, api_key: str) -> None:
        """Perform a non-billable credential check."""
        await self.list_models(api_key)

    @abstractmethod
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
        """Send one user message with ``max_output_tokens`` as the provider's
        max-tokens parameter (:attr:`_MAX_TOKENS_FIELD`), and return the
        provider-reported usage (and completion text when available).

        Only :mod:`cti.services.ai.gateway` may call this for accounted actions.
        """

    def supports_web_research(self, model: str) -> bool:
        """Whether ``model`` can use this provider's own web tools here."""
        return False

    def _require_web_support(self, model: str, options: CompletionOptions | None) -> None:
        if options is not None and options.web_tools and not self.supports_web_research(model):
            raise AiAdapterError(
                make_ai_error(AiErrorCategory.WEB_RESEARCH_UNSUPPORTED), sent=False
            )

    async def inference_test(
        self,
        api_key: str,
        model: str,
        max_output_tokens: int = DEFAULT_INFERENCE_MAX_OUTPUT_TOKENS,
    ) -> AdapterUsage:
        """Send the fixed, explicitly confirmed inference prompt."""
        return await self.complete(
            api_key,
            model,
            INFERENCE_PROMPT,
            max_output_tokens,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    async def _post_payload(
        self,
        url: str,
        *,
        headers: dict[str, str],
        model: str,
        prompt: str,
        max_output_tokens: int,
        timeout: float,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        response = await self._request(
            "POST",
            url,
            headers=headers,
            json={
                "model": model,
                self._MAX_TOKENS_FIELD: max_output_tokens,
                "messages": [{"role": "user", "content": prompt}],
                **(extra or {}),
            },
            timeout=timeout,
        )
        payload = parse_json(response)
        if not isinstance(payload, dict):
            raise AiAdapterError(
                make_ai_error(AiErrorCategory.PROVIDER_ERROR), status_code=response.status_code
            )
        return payload

    async def _post_message(
        self,
        url: str,
        *,
        headers: dict[str, str],
        model: str,
        prompt: str,
        max_output_tokens: int,
        input_field: str,
        output_field: str,
        timeout: float = COMPLETION_TIMEOUT_SECONDS,
        extract_text: bool = True,
    ) -> AdapterUsage:
        payload = await self._post_payload(
            url,
            headers=headers,
            model=model,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            timeout=timeout,
        )
        usage = self._read_usage(payload, input_field, output_field)
        truncated = self._is_truncated(payload)
        if not extract_text:
            return AdapterUsage(usage.input_tokens, usage.output_tokens, truncated=truncated)
        return AdapterUsage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            text=extract_completion_text(payload),
            truncated=truncated,
        )


def extract_completion_text(payload: dict[str, object]) -> str | None:
    """Pull assistant text from OpenAI-style or Anthropic Messages payloads."""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            message = first.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
            if isinstance(first.get("text"), str):
                return first["text"]
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        if parts:
            return "".join(parts)
    return None


def sorted_models(models: list[AiModel]) -> list[AiModel]:
    return sorted(models, key=lambda model: (model.name.casefold(), model.id))
