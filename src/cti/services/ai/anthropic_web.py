"""Read an Anthropic Messages response that used web search and web fetch.

Shapes: platform.claude.com/docs, web-search-tool, web-fetch-tool and
server-tools. Tool errors arrive inside an HTTP 200. Nothing here keeps a query,
a page title or page text.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cti.services.ai.base import WebActivity, parse_token_count
from cti.services.ai.feed_text import safe_http_url

if TYPE_CHECKING:
    from collections.abc import Iterable

MAX_SEARCHES = 5
MAX_FETCHES = 3
MAX_FETCH_TOKENS = 8_000
#: The basic versions: the later ones run code to filter results.
WEB_TOOLS: tuple[dict[str, Any], ...] = (
    {"type": "web_search_20250305", "name": "web_search", "max_uses": MAX_SEARCHES},
    {
        "type": "web_fetch_20250910",
        "name": "web_fetch",
        "max_uses": MAX_FETCHES,
        "max_content_tokens": MAX_FETCH_TOKENS,
    },
)
MAX_SOURCES = 20

_SEARCH_RESULT = "web_search_tool_result"
_FETCH_RESULT = "web_fetch_tool_result"
_TOOL_BLOCKS = frozenset({"server_tool_use", _SEARCH_RESULT, _FETCH_RESULT})
#: Documented codes. Anything else is recorded as "other", never quoted.
_ERROR_CODES = frozenset(
    {
        "too_many_requests",
        "invalid_tool_input",
        "max_uses_exceeded",
        "query_too_long",
        "request_too_large",
        "unavailable",
        "url_too_long",
        "url_not_allowed",
        "url_not_in_prior_context",
        "url_not_accessible",
        "unsupported_content_type",
        "content_too_large",
    }
)


def source_url(value: object) -> str | None:
    """A credential-free http(s) URL that cannot end a CommonMark autolink."""
    url = safe_http_url(value)
    if url is None or "<" in url or ">" in url:
        return None
    return url


def _error_code(content: object) -> str:
    code = content.get("error_code") if isinstance(content, dict) else None
    return code if isinstance(code, str) and code in _ERROR_CODES else "other"


def _urls(items: object, kind: str) -> Iterable[str]:
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and item.get("type") == kind:
            url = source_url(item.get("url"))
            if url is not None:
                yield url


def _billed_searches(payload: dict[str, object]) -> int | None:
    usage = payload.get("usage")
    tools = usage.get("server_tool_use") if isinstance(usage, dict) else None
    return parse_token_count(tools.get("web_search_requests")) if isinstance(tools, dict) else None


def read_web_answer(payload: dict[str, object]) -> tuple[str | None, WebActivity]:
    """The final answer and what the tools did.

    The answer is the text after the last tool block: before it the model only
    narrates. Citations split sentences into blocks, so they join with nothing.
    """
    content = payload.get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    searches = fetches = last_tool = 0
    retrieved = False
    errors: list[str] = []
    hits: set[str] = set()
    fetched: list[str] = []
    for position, block in enumerate(blocks, start=1):
        kind, result = block.get("type"), block.get("content")
        if isinstance(kind, str) and kind in _TOOL_BLOCKS:
            last_tool = position
        if kind == _SEARCH_RESULT:
            if not isinstance(result, list):
                errors.append(_error_code(result))
                continue
            searches += 1
            found = set(_urls(result, "web_search_result"))
            retrieved = retrieved or bool(found)
            hits |= found
        elif kind == _FETCH_RESULT:
            if not isinstance(result, dict) or result.get("type") != "web_fetch_result":
                errors.append(_error_code(result))
                continue
            fetches += 1
            fetched.extend(_urls([result], "web_fetch_result"))
            retrieved = retrieved or bool(fetched)
    answer = [
        block
        for block in blocks[last_tool:]
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    cited = [
        url
        for block in answer
        for url in _urls(block.get("citations"), "web_search_result_location")
        if url in hits
    ]
    text = "".join(str(block["text"]) for block in answer)
    return text or None, WebActivity(
        searches=searches,
        fetches=fetches,
        retrieved=retrieved,
        tool_errors=tuple(errors),
        sources=tuple(dict.fromkeys([*fetched, *cited]))[:MAX_SOURCES],
        billed_searches=_billed_searches(payload),
    )
