"""What the server takes from the writer's Markdown."""

from __future__ import annotations

import re

SUMMARY_MAX_CHARS = 2000

_SUMMARY_MARKER = "## Executive Summary"
_HEADING = re.compile(r"^#{1,6}(?:\s|$)", re.MULTILINE)


def _open_code_at(text: str) -> int | None:
    """Where an unclosed code span starts."""
    runs = list(re.finditer(r"`+", text))
    index = 0
    while index < len(runs):
        closing = next(
            (n for n in range(index + 1, len(runs)) if len(runs[n][0]) == len(runs[index][0])),
            None,
        )
        if closing is None:
            return runs[index].start()
        index = closing + 1
    return None


def _cut(text: str) -> str | None:
    head = text[: SUMMARY_MAX_CHARS - 1]
    if text[len(head)] != " " and " " in head:
        head = head[: head.rindex(" ")]
    code = _open_code_at(head)
    if code is not None:
        head = head[:code]
    # Emphasis markers inside code are code.
    marks = [m.start() for m in re.finditer(r"`+[^`]*`+|\*\*", head) if m[0] == "**"]
    if len(marks) % 2:
        head = head[: marks[-1]]
    head = head.rstrip()
    return f"{head}…" if head else None


def summary_from_markdown(content: str) -> str | None:
    """The first paragraph of the Executive Summary, on one line, Markdown kept."""
    if _SUMMARY_MARKER not in content:
        return None
    section = content.split(_SUMMARY_MARKER, 1)[1]
    section = section[section.find("\n") :] if "\n" in section else ""
    following = _HEADING.search(section)
    if following:
        section = section[: following.start()]
    for paragraph in re.split(r"\n\s*\n", section):
        text = " ".join(paragraph.split())
        if text:
            return text if len(text) <= SUMMARY_MAX_CHARS else _cut(text)
    return None
