"""The saved report's summary (#44)."""

from __future__ import annotations

import pytest

from cti.services.threat_intel import report_text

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
