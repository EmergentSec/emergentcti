"""A KEV catalog in memory, so no test downloads one."""

from __future__ import annotations

from datetime import UTC, datetime

from cti.services.threat_intel import kev

LISTED = "CVE-2026-11111"
NOT_LISTED = "CVE-2026-22222"
VERSION = "2026.11.27"


def use_catalog(*, age_hours: float = 0) -> None:
    from datetime import timedelta

    kev.reset()
    kev._state.catalog = kev._Catalog(
        VERSION,
        "2026-11-27T18:03:12Z",
        datetime.now(UTC) - timedelta(hours=age_hours),
        {LISTED: kev._Entry("2026-11-27", "2026-12-18", "Known")},
    )
    kev._state.loaded = True


def use_no_catalog() -> None:
    """As after a failed download: nothing to use, and no retry yet."""
    kev.reset()
    kev._state.loaded = True
    kev._state.failed_at = datetime.now(UTC)
