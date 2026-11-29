"""Pure text rules for untrusted feed items and model answers (#44).

Everything here runs on hostile input, some of it on the event loop: each
function takes time linear in its input (see ``tests/test_services/test_feed_text.py``).
Contract: ``docs/superpowers/specs/2026-11-29-threat-intel-one-click.md``.
"""
# The look-alike table is the point.
# ruff: noqa: RUF001, SIM905

from __future__ import annotations

import html
import re
import unicodedata
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit, urlunsplit

from cti.models.tlp import TLP_RANK, Tlp
from cti.services.tlp import parse_tlp

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# ── Hidden characters ──────────────────────────────────────────────────────

#: Unicode Default_Ignorable_Code_Point, plus the blank braille pattern.
_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _is_hidden(character: str) -> bool:
    if character in "\n\t":
        return False
    if unicodedata.category(character) in ("Cc", "Cf", "Cs"):
        return True
    code = ord(character)
    return any(low <= code <= high for low, high in _IGNORABLE_RANGES)


def _without(value: str, unwanted: Iterable[str]) -> str:
    return value.translate(dict.fromkeys(map(ord, unwanted)))


def strip_invisible(value: str) -> str:
    """Drop control, format and other default-ignorable characters.

    They can split a delimiter, a marking or a secret so that it is not
    recognised, and hide instructions from a human reader.
    """
    return _without(value, filter(_is_hidden, set(value)))


# ── HTML ───────────────────────────────────────────────────────────────────

_TAG_PATTERN = re.compile(r"</?([a-zA-Z][a-zA-Z0-9:-]*+)([^<>]*+)>")
_INLINE_TAGS = frozenset(
    "a abbr acronym b bdi bdo big cite code data del dfn em font i ins kbd label mark q rp rt "
    "ruby s samp small span strike strong sub sup time tt u var wbr".split()
)
_BLOCK_TAGS = frozenset(
    "address article aside audio blockquote body br button caption center col colgroup dd details "
    "dialog dir div dl dt fieldset figcaption figure footer form frame frameset h1 h2 h3 h4 h5 h6 "
    "head header hgroup hr html iframe img input legend li link main map menu meta nav noscript "
    "object ol option p picture pre section select source style script summary svg table tbody td "
    "template textarea tfoot th thead title tr track ul video".split()
)
_UNESCAPE_ROUNDS = 8


def _unescape(value: str) -> str:
    for _ in range(_UNESCAPE_ROUNDS):
        unescaped = html.unescape(value)
        if unescaped == value:
            break
        value = unescaped
    return value


def _split_comments(value: str) -> tuple[str, list[str]]:
    """The text without HTML comments, and the comments. Not a regex: that is quadratic."""
    kept: list[str] = []
    comments: list[str] = []
    position = 0
    while (start := value.find("<!--", position)) >= 0:
        end = value.find("-->", start + 4)
        if end < 0:
            break
        kept.append(value[position:start])
        comments.append(value[start + 4 : end])
        position = end + 3
    kept.append(value[position:])
    return "".join(kept), comments


# ── Markings ───────────────────────────────────────────────────────────────

#: Look-alikes that NFKD does not decompose, after ``casefold()``.
_CONFUSABLES: Mapping[int, str] = {
    ord(character): latin
    for latin, characters in {
        "a": "аαᴀꓮⲁ",
        "b": "вβʙꓐⲃ",
        "c": "сϲᴄꓚⲥ",
        "d": "ԁᴅꓓ",
        "e": "еεᴇꓰⲉ",
        "f": "ꓝ",
        "g": "ԍɡɢꓖ",
        "h": "нηʜꓧⲏ",
        "i": "іιıɪꓲⲓ",
        "l": "ӏʟꓡլⳑ",
        "m": "мμᴍꓟⲙ",
        "n": "νɴꓠⲛ",
        "o": "оοᴏꓳⲟօ",
        "p": "рρᴘꓑⲣ",
        "r": "ʀꓣᴦг",
        "s": "ѕꜱꓢ",
        "t": "тτᴛꓔⲧ",
        "w": "ԝѡᴡꓪⲱ",
    }.items()
    for character in characters
}
#: Letters in boxes, circles and flags: each block runs A to Z.
_LETTER_BLOCKS = (0x1F130, 0x1F150, 0x1F170, 0x1F1E6)
_LOOK_ALIKES: Mapping[int, str] = {
    **_CONFUSABLES,
    **{start + i: chr(ord("a") + i) for start in _LETTER_BLOCKS for i in range(26)},
    ord(" "): "\n",
    ord(" "): "\n",
    ord("\r"): "\n",
    ord("꞉"): ":",
    ord("∶"): ":",
}

_WORD_PATTERN = re.compile(r"[a-z0-9]+")
_VERSION_PATTERN = re.compile(r"v?\d{1,2}|v|ver|version")
_LABEL_PATTERN = re.compile(r"tlps?(?:v?\d{1,2})?")
#: A restrictive marking glued to preceding text ("sourceTLP:RED").
_GLUED_PATTERN = re.compile(r"tlp\s{0,8}[:=]\s{0,8}(amber|red)(?![a-z0-9])")
_MARKINGS: Mapping[str, Tlp] = {
    "white": Tlp.CLEAR,
    "clear": Tlp.CLEAR,
    "green": Tlp.GREEN,
    "amber": Tlp.AMBER,
    "amberstrict": Tlp.AMBER_STRICT,
    "red": Tlp.RED,
}
_PERMISSIVE = frozenset({Tlp.CLEAR, Tlp.GREEN})
_FILLERS = frozenset(
    "level marking marked classification classified class label labeled labelled color colour code "
    "designation rating status restriction is as at".split()
)
_CONJUNCTIONS = frozenset("and or nor to through vs versus amp".split())
#: Words that qualify the marking before them, even without a list separator.
_QUALIFIERS = frozenset(
    "unknown restricted confidential unspecified undetermined classified secret strict internal "
    "private limited sensitive proprietary embargo embargoed pending tbd but except unless until "
    "however though not only".split()
)
#: What may stand between a label and a permissive marking.
_CONNECTORS = frozenset(":=-_/()[]{}|\"'`*‐‑‒–—―−>")
_SENTENCE_ENDS = frozenset(".!?")
_CLOSING = frozenset(")]}")
#: What may follow a permissive marking without continuing it into a list, next
#: to whitespace. Any other character (``/ | , ; & + =``, …) makes it ambiguous.
_PROSE_CHARACTERS = frozenset(
    ".!?()[]{}\"'`*#<>_:-\u2013\u2014\u201c\u201d\u2018\u2019\u00ab\u00bb"
)
#: Directly between two words, these join them: ``CLEAR-RESTRICTED``.
_JOINERS = frozenset("-_:=\u2010\u2011")
_MAX_GAP = 40
_MAX_WORDS_BEFORE_MARKING = 6
_MAX_WORDS_AFTER_MARKING = 12

#: Restrictiveness. Unspecified (``None``) outranks GREEN: it is never sent out.
_UNSPECIFIED_RANK = 2 * TLP_RANK[Tlp.GREEN] + 1


def _restrictiveness(marking: Tlp | None) -> int:
    return _UNSPECIFIED_RANK if marking is None else 2 * TLP_RANK[marking]


def tightest(*markings: Tlp | None) -> Tlp | None:
    """The most restrictive marking; Unspecified ranks between GREEN and AMBER."""
    return max(markings, key=_restrictiveness)


class _Scan:
    """Markings found in one piece of text."""

    def __init__(self) -> None:
        self.found: set[Tlp] = set()
        #: A label without exactly one known marking.
        self.unknown = False
        #: The same, but only where ``:`` or ``=`` follows the label.
        self.unknown_assignment = False


def _scan(text: str) -> _Scan:
    """Find every TLP label in normalized ``text`` and what follows it."""
    result = _Scan()
    matches = list(_WORD_PATTERN.finditer(text))
    words = [match.group() for match in matches]
    count = len(words)

    def gap(index: int) -> str:
        """Text before word ``index``; a long one is cut, and then never matches."""
        start, end = matches[index - 1].end(), matches[index].start()
        return text[start : min(end, start + _MAX_GAP + 1)]

    def label_end(index: int) -> int | None:
        """Index after the label starting at ``index``, if one does."""
        word = words[index]
        if _LABEL_PATTERN.fullmatch(word) or word == "trafficlightprotocol":
            return index + 1
        following = words[index + 1 : index + 3]
        if word == "traffic" and following == ["light", "protocol"]:
            return index + 3
        if word == "trafficlight" and following[:1] == ["protocol"]:
            return index + 2
        if (
            word == "t"
            and following == ["l", "p"]
            and len(gap(index + 1)) == 1
            and len(gap(index + 2)) == 1
        ):
            return index + 3
        return None

    def marking_at(index: int) -> tuple[Tlp, int] | None:
        if index >= count or words[index] not in _MARKINGS:
            return None
        if words[index] == "amber" and index + 1 < count and words[index + 1] == "strict":
            between = gap(index + 1)
            if len(between) <= 3 and "\n" not in between:
                return Tlp.AMBER_STRICT, index + 2
        return _MARKINGS[words[index]], index + 1

    def after_label(index: int) -> None:
        """``index`` is the first word after a label."""
        connected = True  # Only connectors so far (decides permissive markings).
        separator = False
        newline = False
        inside = False
        for _ in range(_MAX_WORDS_BEFORE_MARKING):
            if index >= count:
                return unknown()
            between = gap(index)
            if len(between) > _MAX_GAP:
                return unknown()
            version_dot = between == "." and words[index].isdigit()
            inside = (inside or any(c in "([{" for c in between)) and not (
                inside and any(c in _CLOSING for c in between)
            )
            for character in () if version_dot else between:
                if character in _CONNECTORS:
                    separator = True
                elif character.isspace():
                    newline = newline or character == "\n"
                else:
                    connected = False
            found = marking_at(index)
            if found is not None:
                marking, index = found
                result.found.add(marking)
                ambiguous = marking in _PERMISSIVE and (
                    not connected or (newline and not separator)
                )
                if also_marked(index, inside=inside) or ambiguous:
                    unknown()
                return None
            next_label = label_end(index)
            if next_label is not None:
                index = next_label
            elif _VERSION_PATTERN.fullmatch(words[index]) or words[index] in _FILLERS:
                index += 1
            else:
                return unknown()
        return unknown()

    def also_marked(index: int, *, inside: bool = False) -> bool:
        """Whether the marking before word ``index`` is not the only one stated.

        A list separator or conjunction after it always makes it ambiguous, as
        does a word that qualifies it. Prose does not: after a space, a spaced
        dash, a bracket, a line or a sentence. Every known marking in the list
        is collected, so a tighter one still counts. ``inside`` means that the
        marking itself was opened by a bracket, whose closing ends nothing.
        """
        ambiguous = False
        ended = False  # The line or sentence did.
        enclosed = False  # The bracket around the whole statement closed.
        joined = False  # A separator or conjunction came just before.
        for _ in range(_MAX_WORDS_AFTER_MARKING):
            start = matches[index - 1].end()
            end = matches[index].start() if index < count else len(text)
            between = text[start : min(end, start + _MAX_GAP + 1)]
            prose = len(between) > _MAX_GAP
            separated = False
            for position, character in enumerate(between):
                following = between[position + 1 : position + 2]
                if character.isalnum():  # Another script: a word, so prose.
                    prose = True
                    break
                if character == "\n" or (character in _SENTENCE_ENDS and following.isspace()):
                    ended = ended or not (separated or joined)
                elif character in _CLOSING:
                    enclosed = enclosed or not inside
                elif not character.isspace() and character not in _PROSE_CHARACTERS:
                    separated = True
            if index < count and label_end(index) is not None:
                return ambiguous  # The next label speaks for itself.
            if between and between[0] in _JOINERS and index < count:
                separated = separated or not any(c.isspace() for c in between)
            if separated and not ended and not enclosed:
                ambiguous = joined = True
            if index >= count or prose:
                return ambiguous
            found = marking_at(index)
            if (found is not None or words[index] in _QUALIFIERS) and ended and not joined:
                return ambiguous  # A new sentence: "TLP:CLEAR. Red Hat".
            if found is not None:
                marking, index = found
                result.found.add(marking)
                ambiguous, joined = True, False
            elif words[index] in _CONJUNCTIONS:
                ambiguous = ambiguous or not (ended or enclosed)
                joined = True
                index += 1
            elif words[index] in _QUALIFIERS:
                ambiguous, joined = True, False
                index += 1
            elif ambiguous and joined:
                joined = False  # An unknown alternative; a known one may follow.
                index += 1
            else:
                return ambiguous
        return True  # Too long to judge.

    def unknown() -> None:
        result.unknown = True
        tail = text[label_stop : label_stop + 8].lstrip()
        if tail[:1] in (":", "="):
            result.unknown_assignment = True

    for index, word in enumerate(words):
        if word.startswith("tlp") and word[3:] in _MARKINGS:
            result.found.add(_MARKINGS[word[3:]])
            if also_marked(index + 1):
                result.unknown = True
            continue
        end = label_end(index)
        if end is not None:
            label_stop = matches[end - 1].end()
            after_label(end)
    for match in _GLUED_PATTERN.finditer(text):
        result.found.add(_MARKINGS[match.group(1)])
    return result


def _markings_in(value: str) -> tuple[set[Tlp], bool]:
    """Every marking in ``value``, and whether any label is not exactly one known marking.

    The text is read several ways, because a tag may join words or separate
    them. All readings can add a known marking. Only the first, what a reader
    would see, and HTML comments decide that a bare label is unknown: links to
    a TLP definition page live in attributes.
    """
    text = _unescape(unicodedata.normalize("NFKD", _unescape(value)))
    text = text.translate(_LOOK_ALIKES).casefold().translate(_LOOK_ALIKES)
    text = _without(
        text,
        (
            character
            for character in set(text)
            if unicodedata.category(character)[0] == "M" or _is_hidden(character)
        ),
    )
    body, comments = _split_comments(text)
    attributes: list[str] = []

    def visible(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _INLINE_TAGS or name in _BLOCK_TAGS:
            attributes.append(match.group(2))
            return "" if name in _INLINE_TAGS else "\n"
        return match.group()

    found: set[Tlp] = set()
    unknown = False
    for piece in (_TAG_PATTERN.sub(visible, body), *comments):
        scan = _scan(piece)
        found |= scan.found
        unknown = unknown or scan.unknown
    for piece in (text, _TAG_PATTERN.sub("", body)):
        found |= _scan(piece).found
    for piece in attributes:
        scan = _scan(piece)
        found |= scan.found
        unknown = unknown or scan.unknown_assignment
    return found, unknown


def feed_item_marking(source: str | None, *texts: str | None) -> Tlp | None:
    """Effective marking of a feed item: its feed's marking and any in its text.

    The rule matches observables (``tlp.effective_tlp_expr``): the most
    restrictive input wins, except that any Unspecified input below AMBER makes
    the result Unspecified, which ``EXTERNAL_AI`` refuses. An invalid source
    marking is Unspecified, and so is any TLP label that is not followed by
    exactly one known marking. So text can only tighten a marking.
    """
    try:
        inputs: list[Tlp | None] = [parse_tlp(source)]
    except ValueError:
        inputs = [None]
    for text in texts:
        if not text:
            continue
        for reading in {text, unquote(text)} if "%" in text else {text}:
            found, unknown = _markings_in(reading)
            inputs.extend(found)
            if unknown:
                inputs.append(None)
    return tightest(*inputs)


# ── Model answers ──────────────────────────────────────────────────────────

_FOOTER_LABELS = ("WISHES:", "FRICTION:", "MISTAKES:")
_FOOTER_LINE_MAX_CHARS = 500


def strip_telemetry_footer(text: str) -> str:
    """Drop the three-line self-report some models append after their answer.

    Only the last three non-blank lines can be removed, and only if they are
    ``MISTAKES:``, ``FRICTION:`` and ``WISHES:`` in that order, one short line
    each. A footer of any other shape stays: text that is not one must never go.
    """
    text = text.rstrip()
    body = text
    for label in _FOOTER_LABELS:
        head, _, line = body.rpartition("\n")
        if len(line) > _FOOTER_LINE_MAX_CHARS or not strip_invisible(line).lstrip(
            " \t*_"
        ).startswith(label):
            return f"{text}\n" if text else ""
        body = head.rstrip()
    return f"{body}\n" if body else ""


def answer_text(text: str | None) -> str:
    """A model's answer without its footer, or ``""`` if nothing readable is left.

    Readable means at least one letter or digit outside HTML tags and comments.
    """
    answer = strip_telemetry_footer(text or "")
    body, _ = _split_comments(_unescape(answer))
    readable = strip_invisible(_TAG_PATTERN.sub("", body))
    return answer if any(character.isalnum() for character in readable) else ""


# ── URLs ───────────────────────────────────────────────────────────────────

_PARAMETER_PATTERN = re.compile(r"(?<=[?&;#])([\w.%-]{1,64})=([^\s&;#\"'<>]*)")
_USERINFO_PATTERN = re.compile(r"://[^\s/?#<>\"']+@")
_NAME_PART_PATTERN = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_SENSITIVE_PARTS = frozenset({"auth", "authorization", "sig", "pwd", "pass", "jwt", "sid", "otp"})
_SENSITIVE_SUBSTRINGS = ("token", "secret", "passw", "signature", "credential", "session")


def _is_sensitive(name: str) -> bool:
    name = unquote(name)
    parts = {part.casefold() for part in _NAME_PART_PATTERN.findall(name)}
    folded = name.casefold()
    return (
        bool(parts & _SENSITIVE_PARTS)
        or any(text in folded for text in _SENSITIVE_SUBSTRINGS)
        or any(part.endswith("key") for part in parts)
    )


def _redact_parameter(match: re.Match[str]) -> str:
    name = match.group(1)
    return f"{name}=REDACTED" if _is_sensitive(name) else match.group()


def redact_url_credentials(text: str) -> str:
    """Drop userinfo and sensitive parameter values from the URLs in ``text``."""
    return _PARAMETER_PATTERN.sub(_redact_parameter, _USERINFO_PATTERN.sub("://", text))


def safe_http_url(value: object) -> str | None:
    """``value`` without credentials, if it is an absolute http(s) URL; else ``None``."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    if any(c.isspace() or _is_hidden(c) for c in set(value)):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        if "@" in parsed.netloc:
            value = urlunsplit(parsed._replace(netloc=parsed.netloc.rpartition("@")[2]))
    except ValueError:
        return None
    cleaned = redact_url_credentials(value)
    return cleaned if len(cleaned) <= 2048 else None
