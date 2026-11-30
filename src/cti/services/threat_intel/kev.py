"""CISA's Known Exploited Vulnerabilities catalog, looked up by this application.

Contract: ``docs/superpowers/specs/2026-11-29-threat-intel-one-click.md`` ("KEV").
"Not listed" needs a whole, recent catalog; anything less is "not checked".
CISA sees a download of the catalog and nothing about any item.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import unicodedata
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cti.core.config import get_settings
from cti.services.ai.feed_text import strip_invisible
from cti.services.threat_intel.bounded_fetch import BoundedFetch

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
_ORIGIN = "https://www.cisa.gov"
#: A copy this old is replaced when a report is generated.
REFRESH_AFTER = timedelta(hours=4)
#: A copy older than this answers nothing. CISA adds entries on working days.
STALE_AFTER = timedelta(hours=48)
#: How long after a failed download the next one is tried.
RETRY_AFTER = timedelta(seconds=60)
FETCH_SECONDS = 5.0
#: How long a report waits for a download, its parsing included.
WAIT_SECONDS = 8.0
#: The catalog had 1,808 entries on 2026-11-30. Fewer than this is a cut one.
MIN_ENTRIES = 1_000
MAX_ENTRIES = 50_000
#: Ids looked up per item.
MAX_CVES = 10

_ID = re.compile(r"CVE-[0-9]{4}-[0-9]{4,19}")
_MENTION = re.compile(r"(?<![A-Za-z0-9])CVE-[0-9]{4}-[0-9]{4,19}(?![A-Za-z0-9])", re.IGNORECASE)
#: Hyphens, dashes and the minus sign, as text editors substitute them.
_DASHES = dict.fromkeys((*range(0x2010, 0x2016), 0x2212), "-")
_VERSION = re.compile(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}(?:\.[0-9]{1,3})?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def cve_ids(*texts: str | None) -> list[str]:
    """Every exact CVE id in ``texts``, upper-cased, in order, once."""
    found: dict[str, None] = {}
    for text in texts:
        plain = unicodedata.normalize("NFKC", strip_invisible(text or "")).translate(_DASHES)
        found.update((match.group().upper(), None) for match in _MENTION.finditer(plain))
    return list(found)


# ── The catalog ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Entry:
    date_added: str
    due_date: str
    ransomware: str | None


@dataclass(frozen=True, slots=True)
class _Catalog:
    version: str
    released: str
    fetched_at: datetime
    entries: dict[str, _Entry]


def _calendar_date(value: object) -> str:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError("date")
    date.fromisoformat(value)
    return value


def _moment(value: object) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("time")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("time zone")
    return moment.astimezone(UTC)


def _read(data: object, fetched_at: datetime) -> _Catalog:
    """A whole, valid catalog, or ``ValueError``. Only the fields used are kept."""
    if not isinstance(data, dict):
        raise ValueError("shape")
    version, count, rows = (
        data.get("catalogVersion"),
        data.get("count"),
        data.get("vulnerabilities"),
    )
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError("version")
    released = _timestamp(_moment(data.get("dateReleased")))
    if not isinstance(rows, list) or not MIN_ENTRIES <= len(rows) <= MAX_ENTRIES:
        raise ValueError("size")
    if type(count) is not int or count != len(rows):
        raise ValueError("count")
    entries: dict[str, _Entry] = {}
    for row in rows:
        cve = row.get("cveID") if isinstance(row, dict) else None
        if not isinstance(cve, str) or not _ID.fullmatch(cve) or cve in entries:
            raise ValueError("id")
        ransomware = row.get("knownRansomwareCampaignUse")
        entries[cve] = _Entry(
            _calendar_date(row.get("dateAdded")),
            _calendar_date(row.get("dueDate")),
            ransomware if ransomware in ("Known", "Unknown") else None,
        )
    return _Catalog(version, released, fetched_at, entries)


def _copy_path() -> Path:
    return Path(get_settings().THREAT_INTEL_DATA_DIR) / "kev_catalog.json"


def _load_copy() -> _Catalog | None:
    try:
        with _copy_path().open("rb") as file:
            raw = file.read(BoundedFetch.MAX_RESPONSE_BYTES + 1)
        if len(raw) > BoundedFetch.MAX_RESPONSE_BYTES:
            return None
        data = json.loads(raw)
        return _read(data, _moment(data.get("fetchedAt") if isinstance(data, dict) else None))
    except (OSError, ValueError, RecursionError):
        return None


def _save_copy(catalog: _Catalog) -> None:
    """Atomically, in CISA's shape, so loading it applies the same checks."""
    data = {
        "catalogVersion": catalog.version,
        "dateReleased": catalog.released,
        "fetchedAt": _timestamp(catalog.fetched_at),
        "count": len(catalog.entries),
        "vulnerabilities": [
            {
                "cveID": cve,
                "dateAdded": entry.date_added,
                "dueDate": entry.due_date,
                "knownRansomwareCampaignUse": entry.ransomware,
            }
            for cve, entry in catalog.entries.items()
        ],
    }
    path = _copy_path()
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("x", encoding="utf-8") as file:
            json.dump(data, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        logger.warning("Could not save the KEV catalog: %s", type(exc).__name__)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


# ── The copy in memory ─────────────────────────────────────────────────────


class _State:
    """Process-local. ``lock`` is held by one worker thread for a whole refresh."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.catalog: _Catalog | None = None
        self.loaded = False
        self.failed_at: datetime | None = None


_state = _State()


def reset() -> None:
    """Forget the copy in memory (tests)."""
    global _state
    _state = _State()


def _current(state: _State) -> _Catalog | None:
    if not state.loaded:
        copy = _load_copy()
        if state.catalog is None:
            state.catalog = copy
        state.loaded = True
    return state.catalog


def _age(catalog: _Catalog) -> timedelta:
    return _now() - catalog.fetched_at


def _refresh() -> None:
    state = _state
    if not state.lock.acquire(timeout=WAIT_SECONDS):
        return
    try:
        catalog = _current(state)
        if catalog is not None and timedelta(0) <= _age(catalog) < REFRESH_AFTER:
            return
        if state.failed_at is not None and timedelta(0) <= _now() - state.failed_at < RETRY_AFTER:
            return
        try:
            response = BoundedFetch()._fetch_response(KEV_URL, timeout=FETCH_SECONDS)
            if response.origin != _ORIGIN:
                raise ValueError("origin")
            fetched = _read(json.loads(response.body), _now())
        except Exception as exc:  # Whatever it is, a report does not depend on it.
            state.failed_at = _now()
            logger.warning("KEV catalog not refreshed: %s", type(exc).__name__)
            return
        state.catalog, state.failed_at = fetched, None
        _save_copy(fetched)
    finally:
        state.lock.release()


async def refresh() -> None:
    """Replace an old copy. Bounded, and never raises: the old copy stays."""
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            await asyncio.to_thread(_refresh)
    except TimeoutError:
        logger.warning("KEV catalog not refreshed in time")


# ── The answer ─────────────────────────────────────────────────────────────


def _usable() -> _Catalog | None:
    catalog = _current(_state)
    if catalog is None or not timedelta(0) <= _age(catalog) <= STALE_AFTER:
        return None
    return catalog


def _answer(cve: str, catalog: _Catalog | None) -> dict[str, Any]:
    entry = None if catalog is None else catalog.entries.get(cve)
    status = "not_checked"
    if catalog is not None:
        status = "not_listed" if entry is None else "listed"
    return {
        "cve": cve,
        "status": status,
        "date_added": None if entry is None else entry.date_added,
        "due_date": None if entry is None else entry.due_date,
        "ransomware": None if entry is None else entry.ransomware,
    }


async def check(cves: Sequence[str]) -> dict[str, Any]:
    """What the copy says now about each id. Reads no network.

    ``status`` is for the item as a whole: ``listed`` if any id is, ``not_listed``
    only if every id was checked.
    """
    catalog = await asyncio.to_thread(_usable) if cves else None
    results = [_answer(cve, catalog) for cve in cves[:MAX_CVES]]
    omitted = max(0, len(cves) - MAX_CVES)
    statuses = {result["status"] for result in results}
    if not results:
        overall = "no_cve"
    elif "listed" in statuses:
        overall = "listed"
    elif "not_checked" in statuses or omitted:
        overall = "not_checked"
    else:
        overall = "not_listed"
    return {
        "status": overall,
        "catalog_version": None if catalog is None else catalog.version,
        "date_released": None if catalog is None else catalog.released,
        "fetched_at": None if catalog is None else _timestamp(catalog.fetched_at),
        "omitted": omitted,
        "results": results,
    }
