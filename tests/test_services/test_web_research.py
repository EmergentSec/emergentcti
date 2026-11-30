"""Anthropic web research: what is sent, and what counts as researched (#44).

Response shapes follow platform.claude.com/docs (web-search-tool, web-fetch-tool,
server-tools, handling-stop-reasons), read 2026-11-30.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from cti.schemas.ai import AiErrorCategory
from cti.services.ai.anthropic import EFFORT_MODELS, WEB_MODELS, AnthropicAdapter
from cti.services.ai.anthropic_web import source_url
from cti.services.ai.base import AdapterUsage, AiAdapterError, CompletionOptions
from cti.services.ai.openai import OpenAiAdapter
from cti.services.ai.openrouter import OpenRouterAdapter
from cti.services.ai.xai import XAiAdapter

if TYPE_CHECKING:
    from pytest_httpx import HTTPXMock

URL = "https://api.anthropic.com/v1/messages"
KEY = "sk-test-not-a-real-key-web-0000"
MODEL = "claude-sonnet-5"
RESEARCH = CompletionOptions(web_tools=True, effort="medium")
WRITE = CompletionOptions(effort="medium")

NARRATION = {"type": "text", "text": "I'll search for that."}
SEARCH = {
    "type": "server_tool_use",
    "id": "srvtoolu_1",
    "name": "web_search",
    "input": {"query": "SECRET-QUERY"},
}
FETCH = {
    "type": "server_tool_use",
    "id": "srvtoolu_2",
    "name": "web_fetch",
    "input": {"url": "https://vendor.example/advisory"},
}


def result(*urls: str) -> dict[str, Any]:
    return {
        "type": "web_search_tool_result",
        "tool_use_id": "srvtoolu_1",
        "content": [
            {
                "type": "web_search_result",
                "url": url,
                "title": "PAGE-TITLE",
                "encrypted_content": "Eqg",
                "page_age": "April 30, 2026",
            }
            for url in urls
        ],
    }


def search_error(code: Any = "unavailable") -> dict[str, Any]:
    return {
        "type": "web_search_tool_result",
        "tool_use_id": "srvtoolu_1",
        "content": {"type": "web_search_tool_result_error", "error_code": code},
    }


def fetched(url: str = "https://vendor.example/advisory") -> dict[str, Any]:
    return {
        "type": "web_fetch_tool_result",
        "tool_use_id": "srvtoolu_2",
        "content": {
            "type": "web_fetch_result",
            "url": url,
            "content": {
                "type": "document",
                "source": {"type": "text", "media_type": "text/plain", "data": "PAGE-TEXT"},
                "title": "PAGE-TITLE",
            },
            "retrieved_at": "2026-11-30T10:30:00Z",
        },
    }


def fetch_error(code: str = "url_not_accessible") -> dict[str, Any]:
    return {
        "type": "web_fetch_tool_result",
        "tool_use_id": "srvtoolu_2",
        "content": {"type": "web_fetch_tool_result_error", "error_code": code},
    }


def cited(text: str, url: str) -> dict[str, Any]:
    return {
        "type": "text",
        "text": text,
        "citations": [
            {
                "type": "web_search_result_location",
                "url": url,
                "title": "PAGE-TITLE",
                "encrypted_index": "Eo8B",
                "cited_text": "PAGE-TEXT",
            }
        ],
    }


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def message(*blocks: Any, stop: Any = "end_turn", **usage: Any) -> dict[str, Any]:
    return {
        "role": "assistant",
        "id": "msg_1",
        "content": list(blocks),
        "stop_reason": stop,
        "usage": {
            "input_tokens": 6039,
            "output_tokens": 931,
            "server_tool_use": {"web_search_requests": 1},
            **usage,
        },
    }


async def research(httpx_mock: HTTPXMock, payload: Any) -> AdapterUsage:
    httpx_mock.add_response(url=URL, json=payload)
    return await AnthropicAdapter().complete(KEY, MODEL, "prompt", 16000, options=RESEARCH)


# ── The request ────────────────────────────────────────────────────────────


async def test_the_research_request_is_exactly_as_documented(httpx_mock: HTTPXMock) -> None:
    await research(httpx_mock, message(SEARCH, result("https://a.example/"), text("x")))
    sent = httpx_mock.get_request()
    assert sent is not None
    assert json.loads(sent.content) == {
        "model": MODEL,
        "max_tokens": 16000,
        "messages": [{"role": "user", "content": "prompt"}],
        "output_config": {"effort": "medium"},
        "tools": [
            {"type": "web_search_20250305", "name": "web_search", "max_uses": 5},
            {
                "type": "web_fetch_20250910",
                "name": "web_fetch",
                "max_uses": 3,
                "max_content_tokens": 8000,
            },
        ],
    }


async def test_the_writer_gets_effort_and_no_tools(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=URL, json=message(text("x")))
    await AnthropicAdapter().complete(KEY, MODEL, "prompt", 16000, options=WRITE)
    sent = httpx_mock.get_request()
    assert sent is not None
    body = json.loads(sent.content)
    assert body["output_config"] == {"effort": "medium"}
    assert "tools" not in body


@pytest.mark.parametrize(
    "model",
    [
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-5-20250929",
        "claude-opus-9",
        "claude-sonnet-5x",
    ],
)
async def test_effort_is_never_sent_to_a_model_not_documented_for_it(
    httpx_mock: HTTPXMock, model: str
) -> None:
    httpx_mock.add_response(url=URL, json=message(text("x")))
    await AnthropicAdapter().complete(KEY, model, "prompt", 10, options=WRITE)
    sent = httpx_mock.get_request()
    assert sent is not None
    assert "output_config" not in json.loads(sent.content)


@pytest.mark.parametrize("adapter", [OpenAiAdapter(), XAiAdapter(), OpenRouterAdapter()])
async def test_other_providers_get_nothing_extra_and_refuse_web_tools(
    httpx_mock: HTTPXMock, adapter: Any
) -> None:
    assert not adapter.supports_web_research("claude-sonnet-5")
    with pytest.raises(AiAdapterError) as caught:
        await adapter.complete(KEY, "m", "prompt", 10, options=RESEARCH)
    assert caught.value.error.category == AiErrorCategory.WEB_RESEARCH_UNSUPPORTED
    assert caught.value.sent is False
    assert httpx_mock.get_requests() == []
    httpx_mock.add_response(json={"choices": [{"message": {"content": "x"}}]})
    await adapter.complete(KEY, "m", "prompt", 10, options=WRITE)
    sent = httpx_mock.get_request()
    assert sent is not None
    assert len(json.loads(sent.content)) == 3  # model, the token limit and messages


def test_models_are_matched_exactly() -> None:
    supports = AnthropicAdapter().supports_web_research
    for model in ("claude-sonnet-5", "claude-opus-5-5", "claude-haiku-4-5-20251001"):
        assert supports(model) and model in WEB_MODELS
    for model in ("claude-3-opus-20240229", "claude-sonnet-5-9", "Claude-Sonnet-5", ""):
        assert not supports(model)
    assert {
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-5-20250929",
    } == WEB_MODELS - EFFORT_MODELS


async def test_an_unlisted_model_is_refused_by_the_adapter_too(httpx_mock: HTTPXMock) -> None:
    with pytest.raises(AiAdapterError) as caught:
        await AnthropicAdapter().complete(KEY, "claude-x", "p", 10, options=RESEARCH)
    assert caught.value.error.category == AiErrorCategory.WEB_RESEARCH_UNSUPPORTED
    assert httpx_mock.get_requests() == []


# ── The answer ─────────────────────────────────────────────────────────────


async def test_the_answer_is_the_text_after_the_last_tool_block(httpx_mock: HTTPXMock) -> None:
    usage = await research(
        httpx_mock,
        message(
            NARRATION,
            SEARCH,
            result("https://a.example/1", "https://b.example/2"),
            text("Now the advisory."),
            FETCH,
            fetched(),
            text("Summary: "),
            cited("it is fixed", "https://a.example/1"),
            text(" in 2.0."),
        ),
    )
    assert usage.text == "Summary: it is fixed in 2.0."
    assert usage.incomplete is None
    assert usage.web is not None
    assert (usage.web.searches, usage.web.fetches, usage.web.tool_errors) == (1, 1, ())
    # Fetched, then cited; b.example was only a search hit.
    assert usage.web.sources == ("https://vendor.example/advisory", "https://a.example/1")


async def test_a_citation_of_something_not_retrieved_is_no_source(httpx_mock: HTTPXMock) -> None:
    usage = await research(
        httpx_mock,
        message(SEARCH, result("https://a.example/"), cited("x", "https://invented.example/")),
    )
    assert usage.incomplete is None
    assert usage.web is not None and usage.web.sources == ()


async def test_sources_are_clean_distinct_and_bounded(httpx_mock: HTTPXMock) -> None:
    bad = [
        "javascript:alert(1)",
        "https://x.example/a b",
        "https://x.example/<script>",
        "https://x.example/>",
        "https://x.example/‮",
        "https://x.example/\n",
        "ftp://x.example/",
        None,
        7,
        {"a": 1},
    ]
    urls = [
        *bad,
        "https://u:p@x.example/?token=abc",
        *[f"https://x.example/{n}" for n in range(30)],
    ]
    blocks = [fetched(u) for u in urls for _ in range(2)]
    usage = await research(httpx_mock, message(FETCH, *blocks, text("x")))
    assert usage.web is not None
    assert len(usage.web.sources) == 20
    assert usage.web.sources[0] == "https://x.example/?token=REDACTED"
    assert usage.web.sources[1:] == tuple(f"https://x.example/{n}" for n in range(19))


@pytest.mark.parametrize(
    ("blocks", "errors"),
    [
        ((text("Not listed in KEV."),), ()),
        ((SEARCH, search_error(), text("x")), ("unavailable",)),
        ((SEARCH, result(), text("x")), ()),
        ((FETCH, fetch_error(), text("x")), ("url_not_accessible",)),
        ((SEARCH, search_error("SECRET text"), text("x")), ("other",)),
        ((SEARCH, search_error({"a": 1}), text("x")), ("other",)),
        ((SEARCH, {"type": "web_search_tool_result", "content": "junk"}, text("x")), ("other",)),
        ((SEARCH, {"type": "web_search_tool_result", "content": ["junk"]}, text("x")), ()),
        ((FETCH, {"type": "web_fetch_tool_result", "content": None}, text("x")), ("other",)),
        ((SEARCH, text("x")), ()),
    ],
)
async def test_nothing_retrieved_is_not_research(
    httpx_mock: HTTPXMock, blocks: tuple[Any, ...], errors: tuple[str, ...]
) -> None:
    usage = await research(httpx_mock, message(*blocks))
    assert usage.incomplete == AiErrorCategory.RESEARCH_NOT_PERFORMED
    assert usage.web is not None
    assert usage.web.tool_errors == errors
    assert usage.web.sources == ()


async def test_one_failed_search_among_good_ones_is_fine(httpx_mock: HTTPXMock) -> None:
    usage = await research(
        httpx_mock,
        message(SEARCH, search_error(), SEARCH, result("https://a.example/"), text("x")),
    )
    assert usage.incomplete is None
    assert usage.web is not None
    assert (usage.web.searches, usage.web.tool_errors) == (1, ("unavailable",))


@pytest.mark.parametrize(
    ("stop", "category", "recorded"),
    [
        ("pause_turn", AiErrorCategory.RESEARCH_INCOMPLETE, "pause_turn"),
        ("refusal", AiErrorCategory.MODEL_REFUSED, "refusal"),
        ("tool_use", AiErrorCategory.PROVIDER_ERROR, "tool_use"),
        ("stop_sequence", AiErrorCategory.PROVIDER_ERROR, "stop_sequence"),
        ("SECRET new reason", AiErrorCategory.PROVIDER_ERROR, "other"),
        (None, AiErrorCategory.PROVIDER_ERROR, "other"),
        (["x"], AiErrorCategory.PROVIDER_ERROR, "other"),
    ],
)
async def test_only_end_turn_is_complete(
    httpx_mock: HTTPXMock, stop: Any, category: AiErrorCategory, recorded: str
) -> None:
    payload = message(SEARCH, result("https://a.example/"), text("x"), stop=stop)
    usage = await research(httpx_mock, payload)
    assert usage.incomplete == category
    assert usage.stop_reason == recorded
    assert usage.truncated is False
    httpx_mock.add_response(url=URL, json=message(text("x"), stop=stop))
    written = await AnthropicAdapter().complete(KEY, MODEL, "p", 10, options=WRITE)
    assert written.incomplete is not None
    assert written.web is None


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
async def test_a_cut_answer_is_truncated_whatever_else_is_wrong(
    httpx_mock: HTTPXMock, stop: str
) -> None:
    usage = await research(httpx_mock, message(text("x"), stop=stop))
    assert usage.truncated is True
    assert usage.incomplete is None


@pytest.mark.parametrize("content", [None, "text", [], ["x", 3, None], {"type": "text"}])
async def test_odd_content_never_raises(httpx_mock: HTTPXMock, content: Any) -> None:
    payload = {**message(), "content": content}
    usage = await research(httpx_mock, payload)
    assert usage.incomplete == AiErrorCategory.RESEARCH_NOT_PERFORMED


# ── Usage and errors ───────────────────────────────────────────────────────


async def test_tool_input_and_search_counts_are_reported(httpx_mock: HTTPXMock) -> None:
    usage = await research(
        httpx_mock,
        message(
            SEARCH,
            result("https://a.example/"),
            text("x"),
            input_tokens=105,
            cache_read_input_tokens=7123,
            cache_creation_input_tokens=7345,
            server_tool_use={"web_search_requests": 4, "web_fetch_requests": 2},
        ),
    )
    assert usage.input_tokens == 105 + 7123 + 7345
    assert usage.output_tokens == 931
    assert usage.web is not None and usage.web.billed_searches == 4


@pytest.mark.parametrize(
    "tool_use", [None, {}, {"web_search_requests": "4"}, {"web_search_requests": True}, 3]
)
async def test_an_unreported_search_count_is_unknown(httpx_mock: HTTPXMock, tool_use: Any) -> None:
    usage = await research(
        httpx_mock,
        message(SEARCH, result("https://a.example/"), text("x"), server_tool_use=tool_use),
    )
    assert usage.web is not None and usage.web.billed_searches is None


@pytest.mark.parametrize("bad", ["7", -1, True])
async def test_garbage_cache_counts_make_the_input_unknown(httpx_mock: HTTPXMock, bad: Any) -> None:
    usage = await research(
        httpx_mock,
        message(SEARCH, result("https://a.example/"), text("x"), cache_read_input_tokens=bad),
    )
    assert usage.input_tokens is None


@pytest.mark.parametrize("tool", ["web search", "Web fetch"])
async def test_a_disabled_tool_is_reported_as_unsupported(httpx_mock: HTTPXMock, tool: str) -> None:
    httpx_mock.add_response(
        url=URL,
        status_code=400,
        json={
            "type": "error",
            "error": {"type": "invalid_request_error", "message": f"{tool} is not enabled for x"},
        },
    )
    with pytest.raises(AiAdapterError) as caught:
        await AnthropicAdapter().complete(KEY, MODEL, "p", 10, options=RESEARCH)
    assert caught.value.error.category == AiErrorCategory.WEB_RESEARCH_UNSUPPORTED
    assert caught.value.status_code == 400


async def test_another_400_stays_a_provider_error(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=URL, status_code=400, json={"error": {"message": "bad"}})
    with pytest.raises(AiAdapterError) as caught:
        await AnthropicAdapter().complete(KEY, MODEL, "p", 10, options=RESEARCH)
    assert caught.value.error.category == AiErrorCategory.PROVIDER_ERROR


# ── A result needs content, not only a URL ─────────────────────────────────


def document(**source: Any) -> dict[str, Any]:
    block = fetched()
    block["content"]["content"] = {"type": "document", "source": source}
    return block


def page(content: Any) -> dict[str, Any]:
    block = fetched()
    block["content"]["content"] = content
    return block


TEXT = {"type": "text", "media_type": "text/plain"}
PDF = {"type": "base64", "media_type": "application/pdf"}


@pytest.mark.parametrize(
    "block",
    [
        page(None),
        page("PAGE-TEXT"),
        page([]),
        page({}),
        page({"type": "document"}),
        page({"type": "document", "source": None}),
        page({"type": "document", "source": "PAGE-TEXT"}),
        page({"type": "image", "source": {**TEXT, "data": "x"}}),
        document(**TEXT),
        document(**TEXT, data=None),
        document(**TEXT, data=7),
        document(**TEXT, data=""),
        document(**TEXT, data=" \n\u200b\u00a0"),
        document(**PDF, data=""),
        document(**PDF, data="===="),
        document(type="base64", media_type="image/png", data="JVBERi0xLjQK"),
        document(type="url", media_type="text/plain", data="x"),
        document(type=["text"], media_type="text/plain", data="x"),
    ],
)
async def test_a_fetch_without_page_content_is_not_retrieved(
    httpx_mock: HTTPXMock, block: dict[str, Any]
) -> None:
    usage = await research(httpx_mock, message(FETCH, block, text("x")))
    assert usage.incomplete == AiErrorCategory.RESEARCH_NOT_PERFORMED
    assert usage.web is not None
    assert (usage.web.fetches, usage.web.sources) == (0, ())
    assert usage.web.tool_errors == ("no_content",)


async def test_a_fetched_pdf_counts(httpx_mock: HTTPXMock) -> None:
    block = document(**PDF, data="JVBERi0xLjQKJcOkw7zDtsOfCjIgMCBvYmo")
    usage = await research(httpx_mock, message(FETCH, block, text("x")))
    assert usage.incomplete is None
    assert usage.web is not None and usage.web.fetches == 1


async def test_a_page_with_an_unusable_url_does_not_count(httpx_mock: HTTPXMock) -> None:
    usage = await research(httpx_mock, message(FETCH, fetched("ftp://x.example/"), text("x")))
    assert usage.incomplete == AiErrorCategory.RESEARCH_NOT_PERFORMED
    assert usage.web is not None and usage.web.tool_errors == ("no_content",)


async def test_an_empty_fetch_does_not_borrow_from_an_earlier_one(httpx_mock: HTTPXMock) -> None:
    empty = document(**TEXT, data="")
    usage = await research(httpx_mock, message(FETCH, fetched(), FETCH, empty, text("x")))
    assert usage.incomplete is None
    assert usage.web is not None
    assert (usage.web.fetches, usage.web.tool_errors) == (1, ("no_content",))
    assert usage.web.sources == ("https://vendor.example/advisory",)


@pytest.mark.parametrize(
    "change",
    [
        {"encrypted_content": None},
        {"encrypted_content": ""},
        {"encrypted_content": 7},
        {"url": "ftp://a.example/"},
        {"url": None},
        {"type": "other"},
    ],
)
async def test_a_search_hit_needs_a_url_and_content(
    httpx_mock: HTTPXMock, change: dict[str, Any]
) -> None:
    block = result("https://a.example/")
    block["content"][0].update(change)
    usage = await research(httpx_mock, message(SEARCH, block, cited("x", "https://a.example/")))
    assert usage.incomplete == AiErrorCategory.RESEARCH_NOT_PERFORMED
    assert usage.web is not None
    assert (usage.web.searches, usage.web.sources) == (1, ())


@pytest.mark.parametrize("field", ["title", "page_age"])
async def test_a_search_hit_does_not_need_its_labels(httpx_mock: HTTPXMock, field: str) -> None:
    block = result("https://a.example/")
    block["content"][0][field] = None
    usage = await research(httpx_mock, message(SEARCH, block, text("x")))
    assert usage.incomplete is None


@pytest.mark.parametrize("url", ["https://x.example/\ud800", "https://x.example/\x7f"])
async def test_a_source_is_storable(httpx_mock: HTTPXMock, url: str) -> None:
    assert source_url(url) is None


# ── Cache writes cost more than input (#44) ────────────────────────────────


@pytest.mark.parametrize(
    ("breakdown", "extra"),
    [
        ({"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 0}, "250"),
        ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1000}, "1000"),
        ({"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 600}, "700"),
        # Not said, or nonsense: the dearer write.
        (None, "1000"),
        ({}, "1000"),
        ({"ephemeral_5m_input_tokens": "1000"}, "1000"),
        ({"ephemeral_5m_input_tokens": 5000}, "1000"),
        ({"ephemeral_5m_input_tokens": -1}, "1000"),
    ],
)
async def test_cache_writes_carry_their_surcharge(
    httpx_mock: HTTPXMock, breakdown: Any, extra: str
) -> None:
    usage = await research(
        httpx_mock,
        message(
            SEARCH,
            result("https://a.example/"),
            text("x"),
            input_tokens=10,
            cache_creation_input_tokens=1000,
            cache_creation=breakdown,
        ),
    )
    assert usage.input_tokens == 1010
    assert usage.cache_write_extra == Decimal(extra)


async def test_the_writer_counts_cached_input_too(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=URL,
        json=message(
            text("x"),
            input_tokens=10,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=1000,
        ),
    )
    usage = await AnthropicAdapter().complete(KEY, MODEL, "p", 10, options=WRITE)
    assert (usage.input_tokens, usage.cache_write_extra) == (1110, Decimal(1000))
