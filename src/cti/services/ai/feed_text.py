"""Pure text rules for untrusted feed items and model answers (#44).

Everything here runs on hostile input, some of it on the event loop: each
function takes time linear in its input (see ``tests/test_services/test_feed_text.py``).
Contract: ``docs/superpowers/specs/2026-11-29-threat-intel-one-click.md``.
"""
# The look-alike table is the point.
# ruff: noqa: RUF001

from __future__ import annotations

import html
import re
import unicodedata
from functools import lru_cache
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


@lru_cache(maxsize=4096)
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
_UNESCAPE_ROUNDS = 8


def _unescape(value: str) -> str:
    for _ in range(_UNESCAPE_ROUNDS):
        unescaped = html.unescape(value)
        if unescaped == value:
            break
        value = unescaped
    return value


def _without_markup(value: str) -> str:
    """Text without HTML comments and tags. Comments are not a regex: that is quadratic."""
    kept: list[str] = []
    position = 0
    while (start := value.find("<!--", position)) >= 0:
        end = value.find("-->", start + 4)
        if end < 0:
            break
        kept.append(value[position:start])
        position = end + 3
    kept.append(value[position:])
    return _TAG_PATTERN.sub("", "".join(kept))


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

_MARKINGS: Mapping[str, Tlp] = {
    "white": Tlp.CLEAR,
    "clear": Tlp.CLEAR,
    "green": Tlp.GREEN,
    "amber": Tlp.AMBER,
    "red": Tlp.RED,
}
#: Any TLP mention: ``tlp`` starting a word (whatever follows it), ending one or
#: running into a marking; spelled out; or its letters alone, up to three
#: characters apart (but not the end of "isn't L.P.").
_MENTION = re.compile(
    r"(?<![a-z])tlp"
    r"|tlps?(?:v?\d{1,2})?(?![a-z0-9])"
    r"|tlp[sv]?[^a-z]{0,12}(?:white|clear|green|amber|red)"
    r"|traffic[^a-z0-9]{0,4}light[^a-z0-9]{0,4}protocol"
    r"|(?<![a-z0-9])(?<![a-z]['\u2019])t[^a-z0-9]{1,3}l[^a-z0-9]{1,3}p(?![a-z0-9])"
)
#: The only text with a mention that may be shared: the statement, alone.
_MARK = r"tlp(?: ?: ?| |-)(?:white|clear|green)"
_STATEMENT = re.compile(rf"\s*(?:{_MARK}|\[{_MARK}\]|\({_MARK}\))[.!]?\s*")
_MARKING_WORD = re.compile(r"(?<![a-z])(?:white|clear|green|red|strict|amber(?:strict)?)(?![a-z])")
#: A tighter marking standing alone, or glued to the label.
_TIGHTER = re.compile(r"(?:(?<![a-z])|(?<=tlp))(?:(amber)[^a-z0-9]{0,3}strict|amber|red)(?![a-z])")
#: How far around a mention a tighter marking belongs to it.
_NEAR_BEFORE, _NEAR_AFTER = 12, 80

#: Numeric entities, and named ones that are closed.
_CLEAN_ENTITY = re.compile(r"&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[a-zA-Z][a-zA-Z0-9]*;)")
#: Escapes nested deeper than this, or in more combinations, are not judged.
_MAX_DECODING_ROUNDS = 6
_MAX_DECODINGS = 64

#: Restrictiveness. Unspecified (``None``) outranks GREEN: it is never sent out.
_UNSPECIFIED_RANK = 2 * TLP_RANK[Tlp.GREEN] + 1


def _restrictiveness(marking: Tlp | None) -> int:
    return _UNSPECIFIED_RANK if marking is None else 2 * TLP_RANK[marking]


def tightest(*markings: Tlp | None) -> Tlp | None:
    """The most restrictive marking; Unspecified ranks between GREEN and AMBER."""
    return max(markings, key=_restrictiveness)


def _clean_entities(value: str) -> str:
    """Decode only entities that cannot take a letter of the text with them."""
    return _CLEAN_ENTITY.sub(lambda m: html.unescape(m.group().rstrip(";") + ";"), value)


def _foldings(value: str) -> str:
    """NFKD without hidden characters and marks, which could split an escape."""
    text = unicodedata.normalize("NFKD", value)
    return _without(
        text, (c for c in set(text) if unicodedata.category(c)[0] == "M" or _is_hidden(c))
    )


def _readings(value: str) -> set[str] | None:
    """Every way to read ``value``; ``None`` if it has too many.

    Percent escapes and entities are decoded in any order until nothing changes,
    and each step is a reading of its own, so decoding can add a mention but
    never remove one (in ``&LTLP``, HTML reads ``&LT`` and leaves ``<LP``). Each
    reading also counts without markup.
    """
    decoded = {_foldings(value)}
    latest = decoded
    for _ in range(_MAX_DECODING_ROUNDS):
        latest = {
            _foldings(decode(text))
            for text in latest
            if "%" in text or "&" in text
            for decode in (unquote, _clean_entities, html.unescape)
        } - decoded
        decoded |= latest
        if not latest:
            break
        if len(decoded) > _MAX_DECODINGS:
            return None
    else:
        return None
    readings: set[str] = set()
    for text in decoded:
        text = _foldings(text.translate(_LOOK_ALIKES).casefold()).translate(_LOOK_ALIKES)
        readings |= {text, _without_markup(text)}
    return readings


def feed_item_marking(source: str | None, *texts: str | None) -> Tlp | None:
    """Effective marking of a feed item: its feed's marking and any in its texts.

    Without a TLP mention the texts change nothing. With one, the item keeps a
    shareable marking only if every mentioning field *is* a permissive statement
    such as ``TLP:CLEAR``, with nothing else in it, and no other field has a
    marking word. Anything else is Unspecified, or a tighter marking found near
    the mention. So texts can only tighten. Nothing is inferred from what stands
    beside a statement: every grammar for that has been bypassed.
    """
    try:
        inputs: list[Tlp | None] = [parse_tlp(source)]
    except ValueError:
        inputs = [None]
    stated = marking_word = False
    for text in texts:
        readings = _readings(text) if text else set()
        if readings is None:
            inputs.append(None)
            continue
        if any(map(_STATEMENT.fullmatch, readings)):
            stated = True
            inputs.append(Tlp.GREEN if any("green" in r for r in readings) else Tlp.CLEAR)
            if all(map(_STATEMENT.fullmatch, readings)):  # Decoding or markup hid nothing.
                continue
        for reading in readings:
            marking_word = marking_word or _MARKING_WORD.search(reading) is not None
            for mention in _MENTION.finditer(reading):
                inputs.append(None)
                near = max(0, mention.start() - _NEAR_BEFORE), mention.end() + _NEAR_AFTER
                for tighter in _TIGHTER.finditer(reading, *near):
                    strict = Tlp.AMBER_STRICT if tighter.group(1) else None
                    inputs.append(strict or _MARKINGS[tighter.group()])
    if stated and marking_word:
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
    readable = strip_invisible(_without_markup(_unescape(answer)))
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
