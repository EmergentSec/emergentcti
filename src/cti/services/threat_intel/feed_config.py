"""The feed configuration file: shape, and the TLP marking each feed declares.

Contract: ``docs/superpowers/specs/2026-11-29-threat-intel-one-click.md``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from cti.core.config import get_settings
from cti.models.tlp import Tlp
from cti.services.ai.feed_text import feed_item_marking, tightest
from cti.services.ai.outbound import redact_feed_text

if TYPE_CHECKING:
    from collections.abc import Mapping

PACKAGE_DIR = Path(__file__).resolve().parent

#: Built-in sources, by the name the aggregator gives them: fixed public URLs.
BUILTIN_ORIGINS: Mapping[str, str] = {
    "NVD": "https://services.nvd.nist.gov",
    "Microsoft": "https://api.msrc.microsoft.com",
    "Cisco": "https://sec.cloudapps.cisco.com",
}
#: Item types only those sources produce (a configured RSS feed is always ``feed``).
BUILTIN_ITEM_TYPES = frozenset({"cve", "advisory"})


class FeedConfigError(ValueError):
    """The configuration is unusable. The message names the key, never its value."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FeedConfigError(message)


def _is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(entry, str) for entry in value)


def validate_config(config: object) -> dict[str, Any]:
    """Check every value the fetch uses, so a mistake has a name instead of a traceback."""
    if not isinstance(config, dict):
        raise FeedConfigError("the top level must be an object")
    feeds = config.get("rss_feeds", [])
    _require(isinstance(feeds, list), '"rss_feeds" must be a list')
    for index, feed in enumerate(feeds):
        where = f'"rss_feeds" entry {index + 1}'
        _require(isinstance(feed, dict), f"{where} must be an object")
        url = feed.get("url")
        _require(isinstance(url, str) and bool(url.strip()), f'{where} needs a "url" string')
        _require(
            "name" not in feed or (isinstance(feed["name"], str) and bool(feed["name"].strip())),
            f'"name" in {where} must be a non-empty string',
        )
    nvd = config.get("nvd", {})
    _require(isinstance(nvd, dict), '"nvd" must be an object')
    days = nvd.get("days_back", 1)
    _require(
        isinstance(days, int | float) and not isinstance(days, bool) and 0 <= days <= 120,
        '"days_back" in "nvd" must be a number from 0 to 120',
    )
    _require(
        isinstance(nvd.get("api_key") or "", str) and (nvd.get("api_key") or "").isascii(),
        '"api_key" in "nvd" must be an ASCII string',
    )
    vendors = config.get("vendors", [])
    _require(isinstance(vendors, list), '"vendors" must be a list')
    for index, vendor in enumerate(vendors):
        _require(
            isinstance(vendor, dict) and isinstance(vendor.get("name", ""), str),
            f'"vendors" entry {index + 1} must be an object with a "name" string',
        )
    filters = config.get("filters", {})
    _require(isinstance(filters, dict), '"filters" must be an object')
    for key in ("keywords", "severity", "products"):
        _require(
            _is_text_list(filters.get(key, [])), f'"{key}" in "filters" must be a list of strings'
        )
    state = config.get("state_file", "feed_state.json")
    _require(
        isinstance(state, str) and "\0" not in state and Path(state).name not in ("", ".", ".."),
        '"state_file" must be a file name',
    )
    return config


def load_config(path: Path) -> dict[str, Any]:
    """Read and check the configuration file. ``OSError`` propagates."""
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):  # Bad JSON, bad UTF-8, absurd nesting.
        raise FeedConfigError("the file is not valid JSON") from None
    return validate_config(config)


# ── Markings ───────────────────────────────────────────────────────────────


def origin(url: object) -> str | None:
    """``scheme://host[:port]`` of an http(s) URL, normalized for comparison."""
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url.strip())
        scheme, host, port = parsed.scheme.lower(), parsed.hostname, parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    host = host.rstrip(".")
    if port in (None, 443 if scheme == "https" else 80):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def storable(value: object, limit: int | None = None) -> str:
    """Storable text: PostgreSQL rejects NUL and lone surrogates.

    Text too long to store is redacted before it is cut: a cut through a secret
    would leave a part that no pattern recognises.
    """
    if not isinstance(value, str):
        return ""
    cleaned = value.replace("\0", "").encode("utf-8", "ignore").decode("utf-8")
    if limit is None or len(cleaned) <= limit:
        return cleaned
    return redact_feed_text(cleaned)[:limit]


def source_label(value: object) -> str:
    """The feed's stored name. An unnamed feed is its URL: keep only the host,
    since a private feed's URL may carry a token."""
    label = storable(value)
    if "://" in label:
        try:
            label = urlsplit(label).hostname or "feed"
        except ValueError:
            label = "feed"
    return storable(label, 255) or "feed"


def _shipped_urls() -> frozenset[str]:
    example = json.loads((PACKAGE_DIR / "config.example.json").read_text(encoding="utf-8"))
    return frozenset(feed["url"] for feed in example["rss_feeds"])


def source_markings(config: Mapping[str, Any]) -> dict[str, str | None]:
    """Marking of each configured RSS feed, by its stored name.

    An explicit valid ``"tlp"`` in the feed's config wins. Otherwise only the
    public feeds shipped with the application are TLP:CLEAR, matched by URL;
    any other feed is Unspecified, which ``EXTERNAL_AI`` refuses. Feeds sharing
    a name take the most restrictive marking, whatever their order.
    """
    shipped = _shipped_urls()
    markings: dict[str, Tlp | None] = {}
    for feed in config.get("rss_feeds", []):
        if "tlp" in feed:
            own = feed_item_marking(str(feed["tlp"]).strip().lower())
        else:
            own = Tlp.CLEAR if feed["url"] in shipped else None
        name = source_label(feed.get("name", feed["url"]))
        markings[name] = tightest(own, markings[name]) if name in markings else own
    return {name: None if own is None else own.value for name, own in markings.items()}


class FetchedMarkings:
    """Source markings for the items of one fetch.

    A default CLEAR vouches for one public host, so it needs the aggregator's
    ``fetched_from`` to show that the response came from that host. An item
    without that fact, or redirected elsewhere, is Unspecified.
    """

    def __init__(self, config: Mapping[str, Any]) -> None:
        self._markings = source_markings(config)
        #: Origins of the feeds whose marking is a default, by stored name.
        self._defaults: dict[str, set[str | None]] = {}
        for feed in config.get("rss_feeds", []):
            if "tlp" not in feed:
                name = source_label(feed.get("name", feed["url"]))
                self._defaults.setdefault(name, set()).add(origin(feed["url"]))

    def of(self, raw: Mapping[str, Any]) -> str | None:
        fetched_from = origin(raw.get("fetched_from"))
        source = raw.get("source")
        if raw.get("type") in BUILTIN_ITEM_TYPES:
            expected = BUILTIN_ORIGINS.get(source) if isinstance(source, str) else None
            return Tlp.CLEAR.value if fetched_from and fetched_from == expected else None
        name = source_label(source)
        marking = self._markings.get(name)
        if name in self._defaults and (
            fetched_from is None or fetched_from not in self._defaults[name]
        ):
            tightened = tightest(None, feed_item_marking(marking))
            return None if tightened is None else tightened.value
        return marking


def current_marking(item_type: str, source_name: str) -> str | None:
    """Marking the configuration gives a stored item's source now. Blocking I/O.

    Built-in sources are not configurable. A feed that is no longer configured,
    or an unusable configuration, is Unspecified.
    """
    if item_type in BUILTIN_ITEM_TYPES:
        return Tlp.CLEAR.value if source_name in BUILTIN_ORIGINS else None
    try:
        config = load_config(Path(get_settings().THREAT_INTEL_DATA_DIR) / "config.json")
    except (OSError, FeedConfigError):
        return None
    return source_markings(config).get(source_name)
