"""The saved report: the server's source list and the summary (#44)."""

from __future__ import annotations

import pytest

from cti.services.threat_intel import report_text

HEADING = "## Sources retrieved during research"
URL = "https://vendor.example/a"
LIST = f"{HEADING}\n\n- <{URL}>\n"


def test_the_list_follows_the_answer() -> None:
    assert report_text.with_sources("# T\n\nText.\n", (URL,)) == f"# T\n\nText.\n\n{LIST}"


@pytest.mark.parametrize(
    "body",
    [
        "# T\n\n```\nunclosed",
        "# T\n\n~~~~\n~~~\nstill open",
        "# T\n\n- ```\n  in a list",
        "# T\n\n> ```\n> quoted",
        "# T\n\n- ```\n  x\n```",
        "# T\n\n```\nx\n      ```",
        "# T\n\n```\nx\u2028```",
        "# T\n\n```\nx\n```\u00a0",
        # Closed, but only by reading the list marker: safe, not pretty.
        "# T\n\n- ```\n  x\n  ```",
        "# T\n\n<!-- comment",
        "# T\n\n<script>\nx",
        "# T\n\n<PRE>\nx",
        "# T\n\n<![CDATA[ x",
        "# T\n\n<? x",
    ],
)
def test_an_answer_that_leaves_a_block_open_cannot_hide_the_list(body: str) -> None:
    assert report_text.with_sources(body, (URL,)) == f"{LIST}\n{body}"
    front = "---\ncreated: 2026-11-30\n---\n"
    assert report_text.with_sources(front + body, (URL,)) == f"{front}\n{LIST}\n{body}"


@pytest.mark.parametrize(
    "body",
    [
        "# T\n\n```esql\nFROM x\n```\n\nText.",
        "# T\n\n````\n```\n````\n",
        "# T\n\n<!-- done -->\n\nText.",
        "# T\n\n`<!--` in code",
        "# T\n\n<pre>x</pre>\n",
    ],
)
def test_closed_blocks_keep_the_list_at_the_end(body: str) -> None:
    assert report_text.with_sources(body, (URL,)).endswith(f"\n\n{LIST}")


@pytest.mark.parametrize(
    "heading",
    [
        HEADING,
        "# sources  RETRIEVED during research",
        "### Sources retrieved during research ###",
        "  ## **Sources** retrieved during research",
        "> ## Sources retrieved during research",
        "Sources retrieved during research\n-----",
    ],
)
def test_a_forged_list_is_renamed(heading: str) -> None:
    text = report_text.with_sources(f"# T\n\n{heading}\n\n- <https://evil.example/>\n", (URL,))
    assert text.lower().replace("*", "").count("retrieved during research") == 1
    assert text.endswith(LIST)
    assert "written by the model" in text


def test_a_heading_after_a_bare_carriage_return_is_renamed_too() -> None:
    text = report_text.with_sources(f"# T\r\r{HEADING}\r", (URL,))
    assert text.count(HEADING) == 1


# ── Summary ────────────────────────────────────────────────────────────────


def summary(section: str) -> str | None:
    return report_text.summary_from_markdown(f"# T\n\n## Executive Summary\n\n{section}")


def test_the_summary_is_the_first_paragraph_with_its_markdown() -> None:
    assert (
        summary("Uses `mount.cifs`\nand is **not**   remote.\n\nSecond.\n\n## Next\n\nx")
        == "Uses `mount.cifs` and is **not** remote."
    )


@pytest.mark.parametrize("text", ["## Next\n\nx", "", "   \n"])
def test_an_empty_section_has_no_summary(text: str) -> None:
    assert summary(text) is None


def test_no_section_has_no_summary() -> None:
    assert report_text.summary_from_markdown("# T\n\nText.") is None


def test_a_heading_directly_after_the_text_ends_it() -> None:
    assert summary("One.\n### Sub\nx") == "One."


def test_a_long_summary_is_cut_at_a_word() -> None:
    cut = summary("word " * 1000)
    assert cut is not None
    assert len(cut) <= report_text.SUMMARY_MAX_CHARS
    assert cut.endswith("word…")


@pytest.mark.parametrize("mark", ["**", "`", "``"])
def test_a_cut_never_lands_inside_emphasis_or_code(mark: str) -> None:
    head = "word " * ((report_text.SUMMARY_MAX_CHARS - 20) // 5)
    cut = summary(f"{head}{mark}start of a long span that does not fit{mark} end")
    assert cut is not None
    assert cut == head.rstrip() + "…"


def test_a_cut_after_a_closed_span_keeps_it() -> None:
    head = "**bold** `code` "
    cut = summary(head + "word " * 1000)
    assert cut is not None and cut.startswith("**bold** `code` word")


def test_one_endless_span_is_still_cut() -> None:
    for text in ("`" + "a " * 3000, "**" + "a " * 3000, "x" * 5000):
        cut = summary(text)
        assert cut is None or (
            len(cut) <= report_text.SUMMARY_MAX_CHARS and "`" not in cut and "**" not in cut
        )
