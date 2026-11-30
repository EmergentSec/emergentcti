"""CISA KEV: never "not listed" unless a whole, recent catalog says so (#44)."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from cti.core.config import get_settings
from cti.services.threat_intel import kev

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_httpx import HTTPXMock

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
LISTED = "CVE-2026-120705"
OTHER = "CVE-2026-99999"


def entry(cve: str, **overrides: Any) -> dict[str, Any]:
    """As in the live catalog (2026-11-27)."""
    return {
        "cveID": cve,
        "vendorProject": "VENDOR-TEXT",
        "product": "PRODUCT-TEXT",
        "vulnerabilityName": "NAME-TEXT",
        "dateAdded": "2026-11-27",
        "shortDescription": "DESCRIPTION-TEXT",
        "requiredAction": "ACTION-TEXT",
        "dueDate": "2026-11-30",
        "knownRansomwareCampaignUse": "Known",
        "forensicTriage": "No",
        "notes": "NOTES-TEXT",
        "cwes": ["CWE-91"],
        **overrides,
    }


def catalog(*extra: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    vulnerabilities = [entry(f"CVE-2020-{n:05d}") for n in range(kev.MIN_ENTRIES)]
    vulnerabilities += [entry(LISTED), *extra]
    return {
        "title": "CISA Catalog of Known Exploited Vulnerabilities",
        "catalogVersion": "2026.11.27",
        "dateReleased": "2026-11-27T18:03:12.5733Z",
        "count": len(vulnerabilities),
        "vulnerabilities": vulnerabilities,
        **overrides,
    }


@pytest.fixture(autouse=True)
def clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[datetime]]:
    monkeypatch.setenv("THREAT_INTEL_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    kev.reset()
    moment = [NOW]
    monkeypatch.setattr(kev, "_now", lambda: moment[0])
    monkeypatch.setattr(kev.BoundedFetch, "_resolve", staticmethod(lambda _host: ["203.0.113.1"]))
    yield moment
    kev.reset()
    get_settings.cache_clear()


def serve(httpx_mock: HTTPXMock, body: Any = None) -> None:
    httpx_mock.add_response(url=kev.KEV_URL, json=catalog() if body is None else body)


async def status(cve: str = LISTED) -> str:
    return (await kev.check([cve]))["results"][0]["status"]


# ── The three answers ──────────────────────────────────────────────────────


async def test_listed_and_not_listed(httpx_mock: HTTPXMock) -> None:
    serve(httpx_mock)
    await kev.refresh()
    assert await kev.check([LISTED, OTHER]) == {
        "status": "listed",
        "catalog_version": "2026.11.27",
        "date_released": "2026-11-27T18:03:12Z",
        "fetched_at": "2026-11-30T12:00:00Z",
        "omitted": 0,
        "results": [
            {
                "cve": LISTED,
                "status": "listed",
                "date_added": "2026-11-27",
                "due_date": "2026-11-30",
                "ransomware": "Known",
            },
            {
                "cve": OTHER,
                "status": "not_listed",
                "date_added": None,
                "due_date": None,
                "ransomware": None,
            },
        ],
    }
    assert (await kev.check([OTHER]))["status"] == "not_listed"


async def test_nothing_fetched_is_not_checked() -> None:
    assert await kev.check([LISTED, OTHER]) == {
        "status": "not_checked",
        "catalog_version": None,
        "date_released": None,
        "fetched_at": None,
        "omitted": 0,
        "results": [
            {
                "cve": cve,
                "status": "not_checked",
                "date_added": None,
                "due_date": None,
                "ransomware": None,
            }
            for cve in (LISTED, OTHER)
        ],
    }


async def test_no_cve_is_its_own_answer() -> None:
    result = await kev.check([])
    assert (result["status"], result["results"]) == ("no_cve", [])


async def test_no_catalog_text_is_passed_on(httpx_mock: HTTPXMock) -> None:
    serve(httpx_mock)
    await kev.refresh()
    assert "-TEXT" not in json.dumps(await kev.check([LISTED]))


async def test_omitted_ids_keep_the_whole_from_being_not_listed(httpx_mock: HTTPXMock) -> None:
    serve(httpx_mock)
    await kev.refresh()
    many = [f"CVE-2026-{n:05d}" for n in range(kev.MAX_CVES + 3)]
    result = await kev.check(many)
    assert len(result["results"]) == kev.MAX_CVES
    assert (result["omitted"], result["status"]) == (3, "not_checked")


@pytest.mark.parametrize("value", ["Maybe", None, 7, "known; <script>"])
async def test_an_odd_ransomware_flag_is_dropped(httpx_mock: HTTPXMock, value: Any) -> None:
    body = catalog(entry("CVE-2026-55555", knownRansomwareCampaignUse=value))
    serve(httpx_mock, body)
    await kev.refresh()
    [result] = (await kev.check(["CVE-2026-55555"]))["results"]
    assert (result["status"], result["ransomware"]) == ("listed", None)


# ── The catalog is accepted whole or not at all ────────────────────────────

BAD: list[Any] = [
    {},
    [],
    "text",
    None,
    catalog(vulnerabilities=[]),
    catalog(vulnerabilities=None),
    catalog(count=5),
    catalog(count="1001"),
    catalog(count=True),
    catalog(catalogVersion="2026.11.27<script>"),
    catalog(catalogVersion=None),
    catalog(dateReleased="yesterday"),
    catalog(dateReleased="2026-11-27T18:03:12"),  # No time zone.
    catalog(dateReleased=None),
    catalog("junk"),  # type: ignore[arg-type]
    catalog(entry("CVE-2026")),
    catalog(entry("cve-2026-12345 ")),
    catalog(entry(None)),  # type: ignore[arg-type]
    catalog(entry("CVE-2026-12345", dateAdded="27/11/2026")),
    catalog(entry("CVE-2026-12345", dueDate="2026-02-30")),
    catalog(entry("CVE-2026-12345", dueDate=None)),
    {**catalog(), "vulnerabilities": catalog()["vulnerabilities"][: kev.MIN_ENTRIES - 1]},
    {
        **catalog(),
        "vulnerabilities": catalog()["vulnerabilities"][: kev.MIN_ENTRIES - 1],
        "count": kev.MIN_ENTRIES - 1,
    },
    catalog(entry(LISTED)),  # The same id twice.
]


@pytest.mark.parametrize("body", BAD, ids=range(len(BAD)))
async def test_a_damaged_catalog_is_not_checked(httpx_mock: HTTPXMock, body: Any) -> None:
    serve(httpx_mock, body if body is not None else "null")
    await kev.refresh()
    assert await status(OTHER) == "not_checked"


@pytest.mark.parametrize(
    "raw", [b"", b"<html>", b"{" * 100_000, b'{"a":' * 60_000, b"\xff\xfe", b"[NaN]"]
)
async def test_unreadable_bodies_are_not_checked(httpx_mock: HTTPXMock, raw: bytes) -> None:
    httpx_mock.add_response(url=kev.KEV_URL, content=raw)
    await kev.refresh()
    assert await status(OTHER) == "not_checked"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(503),
        httpx.Response(404),
        httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=b"x"),
        httpx.Response(200, headers={"Content-Length": str(9 * 1024 * 1024)}, content=b"x"),
    ],
    ids=["503", "404", "compressed", "too-large"],
)
async def test_a_refused_response_is_not_checked(
    httpx_mock: HTTPXMock, answer: httpx.Response
) -> None:
    httpx_mock.add_callback(lambda _request: answer, url=kev.KEV_URL)
    await kev.refresh()
    assert await status(OTHER) == "not_checked"


@pytest.mark.parametrize(
    "target",
    ["https://evil.example/kev.json", "http://www.cisa.gov/kev.json", "https://cisa.gov/kev.json"],
)
async def test_only_www_cisa_gov_may_answer(httpx_mock: HTTPXMock, target: str) -> None:
    httpx_mock.add_response(url=kev.KEV_URL, status_code=302, headers={"Location": target})
    httpx_mock.add_response(url=target, json=catalog(), is_optional=True)
    await kev.refresh()
    assert await status(OTHER) == "not_checked"


async def test_a_redirect_to_a_private_address_is_refused(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def resolve(host: str) -> list[str]:
        return ["8.8.8.8"] if host == "www.cisa.gov" else ["10.0.0.1"]

    monkeypatch.setattr(kev.BoundedFetch, "_resolve", staticmethod(resolve))
    httpx_mock.add_response(
        url=kev.KEV_URL, status_code=302, headers={"Location": "https://internal.example/"}
    )
    await kev.refresh()
    assert await status(OTHER) == "not_checked"
    assert len(httpx_mock.get_requests()) == 1


async def test_the_request_names_nothing_but_the_catalog(httpx_mock: HTTPXMock) -> None:
    serve(httpx_mock)
    await kev.refresh()
    [request] = httpx_mock.get_requests()
    assert str(request.url) == kev.KEV_URL
    assert request.content == b""
    assert request.headers["accept-encoding"] == "identity"
    assert "CVE" not in str(request.headers)


# ── Age ────────────────────────────────────────────────────────────────────


async def test_a_recent_catalog_is_reused(httpx_mock: HTTPXMock, clean: list[datetime]) -> None:
    serve(httpx_mock)
    await kev.refresh()
    clean[0] += kev.REFRESH_AFTER - timedelta(seconds=1)
    await kev.refresh()
    assert len(httpx_mock.get_requests()) == 1


async def test_an_older_one_is_fetched_again(httpx_mock: HTTPXMock, clean: list[datetime]) -> None:
    serve(httpx_mock)
    await kev.refresh()
    clean[0] += kev.REFRESH_AFTER
    serve(httpx_mock, catalog(entry(OTHER), catalogVersion="2026.11.30"))
    await kev.refresh()
    result = await kev.check([OTHER])
    assert (result["status"], result["catalog_version"]) == ("listed", "2026.11.30")


async def test_an_outage_uses_the_copy_until_the_limit_and_then_nothing(
    httpx_mock: HTTPXMock, clean: list[datetime]
) -> None:
    serve(httpx_mock)
    await kev.refresh()
    httpx_mock.add_exception(httpx.ConnectError("down"), url=kev.KEV_URL, is_reusable=True)
    clean[0] = NOW + kev.STALE_AFTER
    await kev.refresh()
    result = await kev.check([LISTED, OTHER])
    assert [r["status"] for r in result["results"]] == ["listed", "not_listed"]
    assert result["fetched_at"] == "2026-11-30T12:00:00Z"  # When it was true, not now.
    clean[0] += timedelta(seconds=1)
    await kev.refresh()
    result = await kev.check([LISTED, OTHER])
    assert [r["status"] for r in result["results"]] == ["not_checked"] * 2
    assert result["catalog_version"] is None


async def test_a_damaged_update_keeps_the_good_copy(
    httpx_mock: HTTPXMock, clean: list[datetime]
) -> None:
    serve(httpx_mock)
    await kev.refresh()
    clean[0] += kev.REFRESH_AFTER
    serve(httpx_mock, catalog(count=1))
    await kev.refresh()
    assert (await kev.check([LISTED]))["fetched_at"] == "2026-11-30T12:00:00Z"


async def test_a_failure_is_not_retried_at_once(
    httpx_mock: HTTPXMock, clean: list[datetime]
) -> None:
    httpx_mock.add_exception(httpx.ConnectError("down"), url=kev.KEV_URL, is_reusable=True)
    await kev.refresh()
    await kev.refresh()
    assert len(httpx_mock.get_requests()) == 1
    clean[0] += kev.RETRY_AFTER
    await kev.refresh()
    assert len(httpx_mock.get_requests()) == 2


async def test_a_copy_from_the_future_is_not_trusted(
    httpx_mock: HTTPXMock, clean: list[datetime]
) -> None:
    serve(httpx_mock)
    await kev.refresh()
    clean[0] -= timedelta(hours=1)  # The clock was set back.
    assert await status(OTHER) == "not_checked"


async def test_a_slow_cisa_cannot_hold_a_report(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kev, "WAIT_SECONDS", 0.2)
    release = threading.Event()

    def stuck(*_args: object, **_kwargs: object) -> Any:
        release.wait(10)
        raise TimeoutError

    monkeypatch.setattr(kev.BoundedFetch, "_fetch_response", stuck)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await kev.refresh()
    assert loop.time() - started < 5
    assert await status(OTHER) == "not_checked"
    release.set()


async def test_refresh_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("SECRET-DETAIL")

    monkeypatch.setattr(kev.BoundedFetch, "_fetch_response", broken)
    await kev.refresh()
    assert await status(OTHER) == "not_checked"


async def test_requests_at_once_share_one_download(httpx_mock: HTTPXMock) -> None:
    serve(httpx_mock)
    await asyncio.gather(*(kev.refresh() for _ in range(5)))
    assert len(httpx_mock.get_requests()) == 1


def test_the_fetch_fits_in_the_wait() -> None:
    assert kev.FETCH_SECONDS + kev.BoundedFetch.FETCH_ABANDON_GRACE_SECONDS < kev.WAIT_SECONDS
    assert kev.WAIT_SECONDS <= 10
    assert kev.REFRESH_AFTER < kev.STALE_AFTER <= timedelta(hours=72)


# ── The saved copy ─────────────────────────────────────────────────────────


async def test_the_copy_survives_a_restart(httpx_mock: HTTPXMock, tmp_path: Path) -> None:
    serve(httpx_mock)
    await kev.refresh()
    kev.reset()
    assert await status() == "listed"
    await kev.refresh()
    assert len(httpx_mock.get_requests()) == 1
    saved = (tmp_path / "kev_catalog.json").read_text()
    assert "-TEXT" not in saved and len(saved) < 500_000
    assert [p.name for p in tmp_path.iterdir()] == ["kev_catalog.json"]


@pytest.mark.parametrize("content", ["", "{}", "[]", '{"fetchedAt": 5}', "\x00", "{" * 50_000])
async def test_a_damaged_copy_is_not_checked(tmp_path: Path, content: str) -> None:
    (tmp_path / "kev_catalog.json").write_text(content)
    assert await status(OTHER) == "not_checked"


async def test_an_old_copy_is_not_used_after_a_restart(
    httpx_mock: HTTPXMock, clean: list[datetime]
) -> None:
    serve(httpx_mock)
    await kev.refresh()
    kev.reset()
    clean[0] += kev.STALE_AFTER + timedelta(seconds=1)
    assert await status() == "not_checked"


async def test_an_unwritable_directory_still_answers(
    httpx_mock: HTTPXMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("THREAT_INTEL_DATA_DIR", str(blocker / "below"))
    get_settings.cache_clear()
    serve(httpx_mock)
    await kev.refresh()
    assert await status() == "listed"


# ── Which ids ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fields", "found"),
    [
        (("CVE-2026-1234", "", ""), ["CVE-2026-1234"]),
        (("cve-2026-1234", "Cve-2026-1234", "x"), ["CVE-2026-1234"]),
        ((None, "b CVE-2026-2222 a CVE-2026-1111", "CVE-2026-3333"),
         ["CVE-2026-2222", "CVE-2026-1111", "CVE-2026-3333"]),
        (("CVE-2026-9999", "CVE-2026-1111", "CVE-2026-9999"), ["CVE-2026-9999", "CVE-2026-1111"]),
        ((None, "(CVE-2026-1234), CVE-2026-12345.", "CVE-2026-1234-related"),
         ["CVE-2026-1234", "CVE-2026-12345"]),
        ((None, "CVE-2026-1234".replace("-", chr(0x2011)), ""), ["CVE-2026-1234"]),
        ((None, "CVE-2026-​1234", ""), ["CVE-2026-1234"]),
        ((None, "CVE-2026-123", "CVE-26-1234"), []),
        ((None, "XCVE-2026-1234 CVE-2026-1234x CVE-2026-" + "1" * 20, ""), []),
        ((None, "CVE-2026-١٢٣٤", ""), []),
        ((None, None, None), []),
        (("not an id", "", ""), []),
    ],
)  # fmt: skip
def test_ids_are_exact_and_ordered(fields: tuple[Any, ...], found: list[str]) -> None:
    assert kev.cve_ids(*fields) == found


def test_ids_are_found_in_linear_time() -> None:
    assert kev.cve_ids(None, "CVE-" * 25_000, "CVE-2026-" * 10_000) == []
