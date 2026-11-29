#!/usr/bin/env python3
"""
Security Feed Aggregator
Monitors threat intel feeds, CVEs, and vendor advisories
"""

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import Lock, Thread
from typing import Any, NamedTuple
from urllib.parse import urljoin

import feedparser
import httpx


class FeedAggregatorError(Exception):
    """Configuration or I/O failure in the feed aggregator."""


def _finite_number(value: Any) -> int | float | None:
    """``value`` when it is a usable number (JSON allows NaN and Infinity), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:  # An integer too large for a float.
        return None


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_global(address: str) -> bool:
    """Whether ``address`` is public, judging an embedded IPv4 address too."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address | None] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            candidates = [ip.ipv4_mapped]
        candidates.append(ip.sixtofour)
        candidates.extend(ip.teredo or ())
        if ip in _NAT64:
            candidates.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return all(c is None or (c.is_global and not c.is_multicast) for c in candidates)


def _origin(url: httpx.URL) -> str:
    return f"{url.scheme}://{url.netloc.decode('ascii', 'replace').rpartition('@')[2]}"


class _Response(NamedTuple):
    body: bytes
    content_type: str | None
    #: ``scheme://host[:port]`` that served the body, after any redirects.
    origin: str


@lru_cache(maxsize=8)
def _secret_pattern(secret: str) -> re.Pattern[str]:
    """Match ``secret`` with any of its characters percent-encoded (or ``+`` for a space)."""
    parts = []
    for char in secret:
        encoded = "".join(f"%{byte:02X}" for byte in char.encode("utf-8", "surrogatepass"))
        options = [re.escape(char), f"(?i:{encoded})"]
        if char == " ":
            options.append(r"\+")
        parts.append(f"(?:{'|'.join(options)})")
    return re.compile("".join(parts))


class _RedactSecretsFilter(logging.Filter):
    """Remove registered secrets from HTTP client log records.

    httpx logs every request URL at INFO (httpcore logs response headers at
    DEBUG), and a redirect or a configured feed URL can carry the NVD key.
    """

    #: Filters do not apply to child loggers, so the emitting ones are named.
    LOGGERS = ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.proxy")

    def __init__(self) -> None:
        super().__init__()
        self._patterns: dict[str, re.Pattern[str]] = {}
        self._lock = Lock()

    def add(self, secret: str) -> None:
        with self._lock:
            self._patterns.setdefault(secret, _secret_pattern(secret))
        for name in self.LOGGERS:
            logging.getLogger(name).addFilter(self)  # A no-op when already attached.

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        with self._lock:
            patterns = tuple(self._patterns.values())
        redacted = message
        for pattern in patterns:
            redacted = pattern.sub("[REDACTED]", redacted)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_HTTP_LOG_FILTER = _RedactSecretsFilter()


class FeedAggregator:
    MAX_RESPONSE_BYTES = 8 * 1024 * 1024
    MAX_REDIRECTS = 3
    #: Wall-clock limit for one fetch: every redirect hop plus the whole body.
    FETCH_TIMEOUT_SECONDS = 30.0
    #: How long past that limit a fetch stuck in a call asyncio cannot interrupt
    #: (a DNS lookup) is waited for before it is abandoned.
    FETCH_ABANDON_GRACE_SECONDS = 1.0
    #: Wall-clock limit shared by all per-CVE MSRC lookups of one run.
    MSRC_LOOKUP_BUDGET_SECONDS = 30.0
    #: Deeper nesting in an item (its ``raw`` provider data) is cut off.
    MAX_ITEM_DEPTH = 32

    def __init__(self, config_path: str = "config.json"):
        """Initialize the feed aggregator with configuration"""
        self.config = self._load_config(config_path)
        self.setup_logging()
        self.state_file = Path(self.config.get("state_file", "feed_state.json"))
        self.state = self._load_state()

    def _load_config(self, config_path: str) -> dict[str, Any]:
        """Load configuration from JSON file; env ``NVD_API_KEY`` overrides empty keys."""
        try:
            with open(config_path) as f:
                config = json.load(f)
        except FileNotFoundError as exc:
            raise FeedAggregatorError(f"Config file not found: {config_path}") from exc
        except json.JSONDecodeError as exc:
            raise FeedAggregatorError(f"Invalid JSON in config file: {exc}") from exc
        nvd = config.setdefault("nvd", {})
        if isinstance(nvd, dict) and not nvd.get("api_key"):
            env_key = os.environ.get("NVD_API_KEY", "").strip()
            if env_key:
                nvd["api_key"] = env_key
        return config

    def setup_logging(self):
        """Use the application's logging; never write log files.

        The API container runs as a non-root user in a read-only working
        directory, so records go to the app's handlers (stdout) instead.
        """
        self.logger = logging.getLogger(__name__)
        level = getattr(logging, str(self.config.get("log_level", "INFO")).upper(), None)
        if isinstance(level, int):
            self.logger.setLevel(level)
        nvd = self.config.get("nvd", {})
        key = nvd.get("api_key") if isinstance(nvd, dict) else None
        if isinstance(key, str) and key:
            _HTTP_LOG_FILTER.add(key)

    def _load_state(self) -> dict[str, Any]:
        """Load previous state to track seen items"""
        if self.state_file.exists():
            try:
                with open(self.state_file, encoding="utf-8") as f:
                    state = json.load(f)
                if isinstance(state, dict) and isinstance(state.get("seen_items"), dict):
                    return state
            except (ValueError, RecursionError):  # Bad JSON, bad UTF-8, absurd nesting.
                pass
            # An unreadable file (OSError) propagates: it may still be intact.
            self.logger.warning("Corrupted state file, starting fresh")
        return {"seen_items": {}, "last_run": None}

    def _save_state(self):
        """Save current state atomically, keeping an existing file's mode."""
        self.state["last_run"] = datetime.now().isoformat()
        temporary_path = self.state_file.with_name(
            f".{self.state_file.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with open(temporary_path, "x", encoding="utf-8") as file:
                json.dump(self.state, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            with suppress(FileNotFoundError):
                shutil.copymode(self.state_file, temporary_path)
            os.replace(temporary_path, self.state_file)
        finally:
            temporary_path.unlink(missing_ok=True)

    def _redact(self, value: str) -> str:
        nvd = self.config.get("nvd", {})
        key = nvd.get("api_key") if isinstance(nvd, dict) else None
        if not isinstance(key, str) or not key:
            return value
        return _secret_pattern(key).sub("[REDACTED]", value)

    def _redact_data(self, value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return self._redact(value)
        if not isinstance(value, (dict, list, tuple)):
            return value
        if depth >= self.MAX_ITEM_DEPTH:
            return "[TRUNCATED]"
        if isinstance(value, dict):
            return {
                self._redact(str(key)): self._redact_data(item, depth + 1)
                for key, item in value.items()
            }
        return [self._redact_data(item, depth + 1) for item in value]

    def _log_fetch_error(self, source: str, exc: Exception) -> None:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        self.logger.error(
            "Error fetching %s: %s%s",
            self._redact(source),
            type(exc).__name__,
            f" HTTP {status}" if status is not None else "",
        )

    @staticmethod
    def _resolve(host: str) -> list[str]:
        """Every address ``host`` resolves to. ``getaddrinfo`` also reads odd IPv4 forms."""
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        return [str(entry[4][0]) for entry in found]

    async def _is_public(self, host: str, response: httpx.Response) -> bool:
        """Whether the host that sent ``response`` is public, or may be."""
        stream = response.extensions.get("network_stream")
        try:
            peer = stream.get_extra_info("server_addr") if stream is not None else None
            if peer and _is_global(str(peer[0])):
                return True  # Whatever its name resolves to now.
            addresses = await asyncio.to_thread(self._resolve, host)
            return not addresses or any(_is_global(address) for address in addresses)
        except (OSError, UnicodeError, ValueError):
            return True

    async def _is_only_public(self, host: str) -> bool:
        """Whether every address of ``host`` is public.

        The connection resolves the name again, so a name whose answer changes
        in between (DNS rebinding) is not caught.
        """
        try:
            addresses = await asyncio.to_thread(self._resolve, host)
            return bool(addresses) and all(_is_global(address) for address in addresses)
        except (OSError, UnicodeError, ValueError):
            return False

    async def _fetch_response_async(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float,
    ) -> _Response:
        """Bound the entire redirect chain and raw transfer by one deadline."""
        current = url
        request_headers = {**(headers or {}), "Accept-Encoding": "identity"}
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                for redirect_count in range(self.MAX_REDIRECTS + 1):
                    target = httpx.URL(current)
                    if target.scheme not in {"http", "https"} or not target.host:
                        raise ValueError("Feed URL must use HTTP or HTTPS")
                    async with client.stream(
                        "GET", current, params=params, headers=request_headers
                    ) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location or redirect_count >= self.MAX_REDIRECTS:
                                raise ValueError("Feed redirect limit reached")
                            next_url = urljoin(str(response.url), location)
                            next_target = httpx.URL(next_url)
                            if (next_target.scheme, next_target.host, next_target.port) != (
                                target.scheme,
                                target.host,
                                target.port,
                            ):
                                request_headers = {"Accept-Encoding": "identity"}
                            if (
                                next_target.host != target.host
                                and await self._is_public(target.host, response)
                                and not await self._is_only_public(next_target.host)
                            ):
                                raise ValueError("Feed redirect to a non-public address")
                            current = next_url
                            params = None
                            continue
                        response.raise_for_status()
                        # Decoding could expand past the size cap before it is checked.
                        encoding = response.headers.get("content-encoding", "").strip().lower()
                        if encoding not in {"", "identity"}:
                            raise ValueError("Encoded feed response is not supported")
                        length = response.headers.get("content-length")
                        if (
                            length is not None
                            and length.isdecimal()
                            and int(length) > self.MAX_RESPONSE_BYTES
                        ):
                            raise ValueError("Feed response exceeds size limit")
                        content = bytearray()
                        async for chunk in response.aiter_raw():
                            content.extend(chunk)
                            if len(content) > self.MAX_RESPONSE_BYTES:
                                raise ValueError("Feed response exceeds size limit")
                        return _Response(
                            bytes(content), response.headers.get("content-type"), _origin(target)
                        )
        raise ValueError("Feed redirect limit reached")

    def _fetch_response(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> _Response:
        """Fetch from a synchronous caller, returning or raising within a bound.

        ``asyncio.timeout`` interrupts every network wait, but not a DNS lookup:
        that runs in a thread which closing the event loop waits for. So the loop
        runs in its own daemon thread, which is abandoned if it overstays. This
        also works when the calling thread already runs an event loop.
        """
        limit = self.FETCH_TIMEOUT_SECONDS if timeout is None else timeout
        result: Future[_Response] = Future()

        def fetch() -> None:
            try:
                value = asyncio.run(
                    self._fetch_response_async(url, params=params, headers=headers, timeout=limit)
                )
            except BaseException as exc:
                result.set_exception(exc)
            else:
                result.set_result(value)

        Thread(target=fetch, name="feed-fetch", daemon=True).start()
        return result.result(timeout=limit + self.FETCH_ABANDON_GRACE_SECONDS)

    def _fetch_bytes(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        return self._fetch_response(url, params=params, headers=headers, timeout=timeout).body

    def _parse_feed(self, url: str) -> Any:
        """Fetch and parse a feed.

        feedparser treats ``bytes`` as a path to open, so the body is always
        wrapped in a stream. Only the content type is passed on, for its charset.
        """
        response = self._fetch_response(url)
        response_headers = {"content-type": response.content_type} if response.content_type else {}
        feed = feedparser.parse(io.BytesIO(response.body), response_headers=response_headers)
        feed["fetched_from"] = response.origin
        return feed

    def _generate_item_id(self, item: dict[str, Any]) -> str:
        """Generate unique ID for an item"""
        content = f"{item.get('title', '')}{item.get('link', '')}{item.get('published', '')}"
        return hashlib.md5(content.encode(errors="replace")).hexdigest()

    def _is_new_item(self, item_id: str) -> bool:
        """Check if item has been seen before"""
        return item_id not in self.state["seen_items"]

    def _mark_seen(self, item_id: str):
        """Mark item as seen"""
        self.state["seen_items"][item_id] = datetime.now().isoformat()

    def _matches_filters(self, item: dict[str, Any]) -> bool:
        """Check if item matches configured filters"""
        filters = self.config.get("filters", {})

        # Keyword filter
        keywords = filters.get("keywords", [])
        if keywords:
            text = f"{item.get('title', '')} {item.get('description', '')}".lower()
            if not any(kw.lower() in text for kw in keywords):
                return False

        # Severity filter (for CVEs)
        severity_filter = filters.get("severity", [])
        if (
            severity_filter
            and "severity" in item
            and item["severity"].lower() not in [s.lower() for s in severity_filter]
        ):
            return False

        # Product filter
        products = filters.get("products", [])
        if products:
            text = f"{item.get('title', '')} {item.get('description', '')}".lower()
            if not any(prod.lower() in text for prod in products):
                return False

        return True

    def fetch_rss_feeds(self) -> list[dict[str, Any]]:
        """Fetch and parse RSS/Atom feeds"""
        items = []
        feeds = self.config.get("rss_feeds", [])

        for feed_config in feeds:
            try:
                url = feed_config["url"]
                source = feed_config.get("name", url)
                self.logger.info("Fetching feed: %s", self._redact(str(source)))
                feed = self._parse_feed(url)

                items.extend(self._new_entry_items(feed, source, "feed"))

                self.logger.info(
                    "Found %s new items from %s", len(items), self._redact(str(source))
                )

            except Exception as exc:
                source = (
                    str(feed_config.get("name", feed_config.get("url", "unknown")))
                    if isinstance(feed_config, dict)
                    else "unknown"
                )
                self._log_fetch_error(source, exc)

        return items

    def _new_entry_items(
        self,
        feed: Any,
        source: str,
        item_type: str,
        *,
        enrich: Callable[[dict[str, Any], Any], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Build items for unseen entries, skipping malformed ones.

        ``enrich`` may do network lookups, so it runs for unseen entries only.
        """
        items = []
        for entry in feed.entries:
            try:
                # The fallback is part of the item ID, so it stays limited to RSS feeds.
                fallback = entry.get("updated", "") if item_type == "feed" else ""
                item = {
                    "source": source,
                    "type": item_type,
                    "title": entry.get("title", ""),
                    "link": entry.get("link", ""),
                    "description": entry.get("summary", ""),
                    "published": entry.get("published", fallback),
                    "raw": entry,
                    # Callers decide what an item from another host is worth.
                    "fetched_from": feed.get("fetched_from"),
                }
                item_id = self._generate_item_id(item)
                if not self._is_new_item(item_id):
                    continue
                if enrich is not None:
                    enrich(item, entry)
                if self._matches_filters(item):
                    items.append(item)
                    self._mark_seen(item_id)
            except Exception as exc:
                self.logger.warning(
                    "Skipping malformed item from %s: %s",
                    self._redact(str(source)),
                    type(exc).__name__,
                )
        return items

    def fetch_nvd_cves(self) -> list[dict[str, Any]]:
        """Fetch recent CVEs from NVD API"""
        items = []
        nvd_config = self.config.get("nvd", {})
        if not isinstance(nvd_config, dict):
            self.logger.error("Invalid NVD feed configuration")
            return items

        if not nvd_config.get("enabled", False):
            return items

        api_key = nvd_config.get("api_key")
        days_back = nvd_config.get("days_back", 1)

        # Calculate date range
        end_date = datetime.now()
        start_date = end_date - timedelta(days=days_back)

        url = "https://services.nvd.nist.gov/rest/json/cves/2.0"
        params = {
            "pubStartDate": start_date.strftime("%Y-%m-%dT00:00:00.000"),
            "pubEndDate": end_date.strftime("%Y-%m-%dT23:59:59.999"),
        }

        headers = {}
        if api_key:
            headers["apiKey"] = api_key

        try:
            self.logger.info("Fetching CVEs from NVD")
            response = self._fetch_response(url, params=params, headers=headers)
            data = json.loads(response.body)
            vulnerabilities = data.get("vulnerabilities", [])

            for vuln in vulnerabilities:
                try:
                    item = {**self._nvd_item(vuln), "fetched_from": response.origin}
                    item_id = self._generate_item_id(item)
                    if self._is_new_item(item_id) and self._matches_filters(item):
                        items.append(item)
                        self._mark_seen(item_id)
                except Exception as exc:
                    self.logger.warning("Skipping malformed NVD item: %s", type(exc).__name__)

            self.logger.info(f"Found {len(items)} new CVEs from NVD")

            # Respect rate limits
            time.sleep(6 if not api_key else 0.6)

        except Exception as exc:
            self._log_fetch_error("NVD CVEs", exc)

        return items

    @staticmethod
    def _nvd_item(vuln: Any) -> dict[str, Any]:
        """Build an item from one NVD entry.

        An entry without a CVE id is malformed and raises. Any other unusable
        field is replaced by its default, so the CVE itself is kept.
        """

        def cvss(metrics: Any, version: str) -> dict[str, Any] | None:
            try:
                data = metrics[version][0]["cvssData"]
            except (KeyError, IndexError, TypeError):
                return None
            return data if isinstance(data, dict) else None

        cve = vuln["cve"]
        cve_id = cve["id"]
        if not isinstance(cve_id, str) or not cve_id:
            raise ValueError("NVD entry has no CVE id")

        # Extract severity
        metrics = cve.get("metrics")
        severity = "UNKNOWN"
        cvss_score = None
        if (data := cvss(metrics, "cvssMetricV31")) is not None:
            severity = data.get("baseSeverity", "UNKNOWN")
            cvss_score = _finite_number(data.get("baseScore"))
        elif (data := cvss(metrics, "cvssMetricV2")) is not None:
            cvss_score = _finite_number(data.get("baseScore"))
            # Map CVSS v2 score to severity
            if cvss_score is not None:
                severity = "HIGH" if cvss_score >= 7 else "MEDIUM" if cvss_score >= 4 else "LOW"

        descriptions = cve.get("descriptions")
        description = next(
            (
                d["value"]
                for d in (descriptions if isinstance(descriptions, list) else [])
                if isinstance(d, dict) and d.get("lang") == "en" and isinstance(d.get("value"), str)
            ),
            "",
        )
        published = cve.get("published")
        return {
            "source": "NVD",
            "type": "cve",
            "cve_id": cve_id,
            "title": f"{cve_id}: {description[:100]}...",
            "link": f"https://nvd.nist.gov/vuln/detail/{cve_id}",
            "description": description,
            "severity": severity if isinstance(severity, str) else "UNKNOWN",
            "cvss_score": cvss_score,
            "published": published if isinstance(published, str) else "",
            "raw": cve,
        }

    def fetch_vendor_advisories(self) -> list[dict[str, Any]]:
        """Fetch vendor security advisories"""
        items = []
        vendors = self.config.get("vendors", [])

        for vendor_config in vendors:
            if not isinstance(vendor_config, dict):
                self.logger.error("Invalid vendor feed configuration")
                continue
            vendor_name = vendor_config.get("name", "")
            if not isinstance(vendor_name, str):
                self.logger.error("Invalid vendor feed name")
                continue
            if not vendor_config.get("enabled", True):
                self.logger.info("Skipping disabled vendor: %s", self._redact(str(vendor_name)))
                continue

            if vendor_name.lower() == "microsoft":
                items.extend(self._fetch_microsoft_advisories(vendor_config))
            elif vendor_name.lower() == "cisco":
                items.extend(self._fetch_cisco_advisories(vendor_config))
            # Add more vendors as needed

        return items

    def _fetch_microsoft_advisories(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        """Fetch Microsoft security advisories"""
        items = []

        # Microsoft Security Update Guide RSS
        url = "https://api.msrc.microsoft.com/update-guide/rss"

        try:
            self.logger.info("Fetching Microsoft advisories")
            feed = self._parse_feed(url)
            lookup_deadline = time.monotonic() + self.MSRC_LOOKUP_BUDGET_SECONDS

            def add_severity(item: dict[str, Any], entry: Any) -> None:
                # Extract CVE number from GUID or title
                cve_number = entry.get("id", "")
                if not cve_number and "CVE-" in item["title"]:
                    cve_number = next(
                        (part for part in item["title"].split() if part.startswith("CVE-")), ""
                    )
                remaining = lookup_deadline - time.monotonic()
                if cve_number.startswith("CVE-") and remaining > 0:
                    severity_data = self._fetch_microsoft_cve_details(
                        cve_number, timeout=min(self.FETCH_TIMEOUT_SECONDS, remaining)
                    )
                    if severity_data:
                        item.update(severity_data)

            items.extend(self._new_entry_items(feed, "Microsoft", "advisory", enrich=add_severity))

            self.logger.info(f"Found {len(items)} new Microsoft advisories")

        except Exception as exc:
            self._log_fetch_error("Microsoft advisories", exc)

        return items

    def _fetch_microsoft_cve_details(
        self, cve_number: str, *, timeout: float | None = None
    ) -> dict[str, Any] | None:
        """Fetch detailed CVE information from Microsoft MSRC API"""
        try:
            url = f"https://api.msrc.microsoft.com/sug/v2.0/en-US/vulnerability/{cve_number}"
            response = self._fetch_response(url, timeout=timeout)
            if response.origin != _origin(httpx.URL(url)):
                raise ValueError("MSRC lookup was redirected to another host")
            data = json.loads(response.body)
            if isinstance(data, dict):
                severity = data.get("severity", "UNKNOWN")
                impact = data.get("impact", "")
                base_score = data.get("baseScore")
                temporal_score = data.get("temporalScore")

                result = {"severity": severity.upper() if severity else "UNKNOWN", "impact": impact}

                # Add CVSS scores if available
                if base_score:
                    with suppress(ValueError, TypeError):
                        result["cvss_score"] = float(base_score)

                if temporal_score:
                    with suppress(ValueError, TypeError):
                        result["cvss_temporal_score"] = float(temporal_score)

                # Map Microsoft severity to standard severity levels
                severity_mapping = {
                    "CRITICAL": "CRITICAL",
                    "IMPORTANT": "HIGH",
                    "MODERATE": "MEDIUM",
                    "LOW": "LOW",
                }

                if result["severity"] in severity_mapping:
                    result["severity"] = severity_mapping[result["severity"]]

                return result

        except Exception as exc:
            self.logger.debug("Error fetching Microsoft CVE details: %s", type(exc).__name__)
            return None
        return None

    def _fetch_cisco_advisories(self, config: dict[str, Any]) -> list[dict[str, Any]]:
        """Fetch Cisco security advisories"""
        items = []

        # Cisco Security Advisories RSS
        url = "https://sec.cloudapps.cisco.com/security/center/events.x?mode=rssfeed"

        try:
            self.logger.info("Fetching Cisco advisories")
            feed = self._parse_feed(url)

            items.extend(self._new_entry_items(feed, "Cisco", "advisory"))

            self.logger.info(f"Found {len(items)} new Cisco advisories")

        except Exception as exc:
            self._log_fetch_error("Cisco advisories", exc)

        return items

    def aggregate(self, save_state: bool = True) -> dict[str, Any]:
        """Aggregate all sources and generate a report.

        By default the IDs of the returned items are saved as seen before this
        returns, so items the caller then fails to store are never returned
        again. A caller that stores items should instead pass
        ``save_state=False``, store them, and call :meth:`commit_state` once that
        succeeded. If it did not, discard this instance: the seen IDs stay in its
        memory, while a new instance reloads the previous state.
        """
        self.logger.info("Starting feed aggregation")

        all_items = []

        # Fetch from all sources
        for fetch in (self.fetch_rss_feeds, self.fetch_nvd_cves, self.fetch_vendor_advisories):
            try:
                for item in fetch():
                    normalized = self._normalize_item(item)
                    if normalized is not None:
                        all_items.append(normalized)
            except Exception as exc:
                self.logger.error("Feed source failed: %s", type(exc).__name__)

        # Sort by severity and date
        severity_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}
        all_items.sort(
            key=lambda x: (
                severity_order.get(x.get("severity", "UNKNOWN"), 4),
                x.get("published", ""),
            ),
            reverse=True,
        )

        # Generate report
        report = self._redact_data(
            {
                "timestamp": datetime.now().isoformat(),
                "total_items": len(all_items),
                "summary": self._generate_summary(all_items),
                "items": all_items,
            }
        )

        # Save state
        if save_state:
            # Not commit_state(): subclasses defer saving by overriding _save_state().
            self._save_state()

        self.logger.info(f"Aggregation complete: {len(all_items)} total items")

        return report

    def commit_state(self) -> None:
        """Save the seen IDs after ``aggregate(save_state=False)``. See :meth:`aggregate`."""
        self._save_state()

    @staticmethod
    def _normalize_item(item: Any) -> dict[str, Any] | None:
        """Coerce the fields sorting, the summary and reports rely on; None drops the item."""
        if not isinstance(item, dict):
            return None
        normalized = item.copy()
        defaults = {
            "source": "Unknown",
            "type": "unknown",
            "title": "",
            "link": "",
            "description": "",
            "published": "",
        }
        # Optional: feed items have neither field.
        if "severity" in normalized:
            defaults["severity"] = "UNKNOWN"
        for field, default in defaults.items():
            value = normalized.get(field)
            normalized[field] = (
                # JSON may hold lone surrogates, which no UTF-8 file can.
                value.encode(errors="replace").decode() if isinstance(value, str) else default
            )
        if "cvss_score" in normalized:
            normalized["cvss_score"] = _finite_number(normalized["cvss_score"])
        return normalized

    def _generate_summary(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Generate summary statistics"""
        summary = {"by_source": {}, "by_type": {}, "by_severity": {}}

        for item in items:
            # By source
            source = item.get("source", "Unknown")
            summary["by_source"][source] = summary["by_source"].get(source, 0) + 1

            # By type
            item_type = item.get("type", "unknown")
            summary["by_type"][item_type] = summary["by_type"].get(item_type, 0) + 1

            # By severity
            severity = item.get("severity", "N/A")
            summary["by_severity"][severity] = summary["by_severity"].get(severity, 0) + 1

        return summary

    def save_json_report(self, report: dict[str, Any], output_file: str | None = None):
        """Save report as JSON"""
        if output_file is None:
            output_file = f"feed_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"

        with open(output_file, "w") as f:
            json.dump(self._redact_data(report), f, indent=2)

        self.logger.info("JSON report saved")

    def generate_human_readable(self, report: dict[str, Any]) -> str:
        """Generate human-readable summary"""
        report = self._redact_data(report)
        lines = []
        lines.append("=" * 80)
        lines.append("SECURITY FEED AGGREGATOR REPORT")
        lines.append("=" * 80)
        lines.append(f"Generated: {report['timestamp']}")
        lines.append(f"Total Items: {report['total_items']}")
        lines.append("")

        # Summary section
        lines.append("SUMMARY")
        lines.append("-" * 80)

        summary = report["summary"]

        lines.append("\nBy Source:")
        for source, count in sorted(summary["by_source"].items(), key=lambda x: x[1], reverse=True):
            lines.append(f"  {source}: {count}")

        lines.append("\nBy Type:")
        for item_type, count in sorted(
            summary["by_type"].items(), key=lambda x: x[1], reverse=True
        ):
            lines.append(f"  {item_type}: {count}")

        lines.append("\nBy Severity:")
        for severity, count in sorted(
            summary["by_severity"].items(), key=lambda x: x[1], reverse=True
        ):
            lines.append(f"  {severity}: {count}")

        # Detailed items
        lines.append("\n" + "=" * 80)
        lines.append("DETAILED FINDINGS")
        lines.append("=" * 80)

        for idx, item in enumerate(report["items"], 1):
            lines.append(f"\n[{idx}] {item['title']}")
            lines.append(f"    Source: {item['source']} | Type: {item['type']}")
            if "severity" in item:
                sev_line = f"    Severity: {item['severity']}"
                if item.get("cvss_score"):
                    sev_line += f" (CVSS: {item['cvss_score']})"
                lines.append(sev_line)
            lines.append(f"    Link: {item['link']}")
            if item.get("published"):
                lines.append(f"    Published: {item['published']}")
            lines.append(f"    Description: {item['description'][:200]}...")

        lines.append("\n" + "=" * 80)
        lines.append("END OF REPORT")
        lines.append("=" * 80)

        return "\n".join(lines)

    def save_human_readable(self, report: dict[str, Any], output_file: str | None = None):
        """Save human-readable report"""
        if output_file is None:
            output_file = f"feed_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"

        content = self.generate_human_readable(report)

        with open(output_file, "w") as f:
            f.write(content)

        self.logger.info("Human-readable report saved")

        return content


def main():
    """Main entry point"""
    import argparse

    # Standalone CLI only: the API process owns logging configuration.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    parser = argparse.ArgumentParser(description="Security Feed Aggregator")
    parser.add_argument(
        "--config", default="config.json", help="Path to configuration file (default: config.json)"
    )
    parser.add_argument("--json-output", help="Path to JSON output file")
    parser.add_argument("--text-output", help="Path to text output file")
    parser.add_argument(
        "--print", action="store_true", help="Print human-readable report to stdout"
    )

    args = parser.parse_args()

    # Initialize aggregator
    aggregator = FeedAggregator(args.config)

    # Run aggregation
    report = aggregator.aggregate()

    # Save JSON report
    aggregator.save_json_report(report, args.json_output)

    # Save/print human-readable report
    if args.text_output or args.print:
        readable = aggregator.generate_human_readable(report)

        if args.text_output:
            with open(args.text_output, "w") as f:
                f.write(readable)
            print(f"Text report saved to: {args.text_output}")

        if args.print:
            print("\n" + readable)


if __name__ == "__main__":
    main()
