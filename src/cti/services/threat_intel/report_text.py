"""What the server adds to, and takes from, the writer's Markdown."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

SUMMARY_MAX_CHARS = 2000
SOURCES_HEADING = "Sources retrieved during research"

_SUMMARY_MARKER = "## Executive Summary"
_HEADING = re.compile(r"^#{1,6}(?:\s|$)", re.MULTILINE)
_CONTAINER = re.compile(r"(?:\s|>|[-*+](?=\s)|\d{1,9}[.)](?=\s))*")
_INDENT = re.compile(r" {0,3}(?! )")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)", re.DOTALL)
_HTML_BLOCKS = (
    (re.compile(r"<!--"), re.compile(r"-->")),
    (re.compile(r"<\?"), re.compile(r"\?>")),
    (re.compile(r"<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(r"<![A-Za-z]"), re.compile(r">")),
    (
        re.compile(r"<(?:script|pre|style|textarea)(?:[\s>]|$)", re.IGNORECASE),
        re.compile(r"</(?:script|pre|style|textarea)>", re.IGNORECASE),
    ),
)
#: As ``FRONTMATTER_LINE`` in the frontend's ReportContent.
_FRONTMATTER_LINE = re.compile(r"(?:[\w-]+:(?:\s.*)?|\s+\S.*|\s*- .*)")


# ── Sources ────────────────────────────────────────────────────────────────


def _ends_open(lines: Sequence[str], prefix: re.Pattern[str]) -> bool:
    """Whether a fence or raw HTML block is still open after ``lines``."""
    fence = ""
    html_end: re.Pattern[str] | None = None
    for line in lines:
        if html_end is not None:
            if html_end.search(line):
                html_end = None
            continue
        start = prefix.match(line)
        if start is None:  # Indented too far to open or close anything.
            continue
        text = line[start.end() :]
        marker = _FENCE.fullmatch(text)
        if fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip(" \t")
            ):
                fence = ""
            continue
        if marker and not (marker[1][0] == "`" and "`" in marker[2]):
            fence = marker[1]
            continue
        for opener, end in _HTML_BLOCKS:
            found = opener.match(text)
            if found:
                # "<!-->" closes itself, as in CommonMark.
                html_end = None if end.search(text, found.end() - 2) else end
                break
    return bool(fence) or html_end is not None


def _could_hide_what_follows(body: str) -> bool:
    """Read both with and without list and quote markers: either may be right."""
    lines = body.split("\n")
    return any(_ends_open(lines, prefix) for prefix in (_CONTAINER, _INDENT))


def _rename_forged_heading(line: str) -> str:
    words = "".join(c for c in line.casefold() if c.isalnum())
    if words != "".join(c for c in SOURCES_HEADING.casefold() if c.isalnum()):
        return line
    marks = re.match(r"[^\w]*", line)
    prefix = re.sub(r"[*_]", "", marks[0]) if marks else ""
    return f"{prefix}Sources written by the model"


def _frontmatter_end(body: str) -> int:
    """Where the metadata at the very start ends, or 0. Only what readers strip."""
    lines = body.split("\n")
    if lines[0].rstrip() != "---":
        return 0
    position = len(lines[0]) + 1
    for number, line in enumerate(lines[1:], start=1):
        position += len(line) + 1
        if line.rstrip() == "---":
            return position if number > 1 else 0
        if not _FRONTMATTER_LINE.fullmatch(line):
            return 0
    return 0


def with_sources(body: str, sources: Sequence[str]) -> str:
    """``body`` with the server's own list of what the web tools returned.

    ``sources`` must be safe in a CommonMark autolink. The list goes last, or
    first when the answer leaves a block open that would swallow it.
    """
    # The line endings Markdown knows, and no others.
    body = re.sub(r"\r\n?", "\n", body)
    body = "\n".join(map(_rename_forged_heading, body.split("\n")))
    listed = "\n".join(f"- <{url}>" for url in sources) or "No page was opened or cited."
    section = f"## {SOURCES_HEADING}\n\n{listed}\n"
    if not _could_hide_what_follows(body):
        return f"{body.rstrip()}\n\n{section}"
    end = _frontmatter_end(body)
    front = f"{body[:end].rstrip()}\n\n" if end else ""
    return f"{front}{section}\n{body[end:]}"


# ── Summary ────────────────────────────────────────────────────────────────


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
