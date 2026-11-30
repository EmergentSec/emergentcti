"""Feed fetch: off the event loop, single-flight, persisted, no server paths."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cti.core.config import get_settings
from cti.models.audit import AuditEvent
from cti.models.threat_intel import ThreatIntelItem
from cti.services.threat_intel import feed_aggregator, feed_sandbox, pipeline
from tests.policy_helpers import non_admin_client

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from fastapi import FastAPI
    from httpx import AsyncClient
    from pytest_httpx import HTTPXMock
    from sqlalchemy.ext.asyncio import AsyncSession

BASE = "/api/v1/threat-intel"
RAW_ITEM = {
    "source": "NVD",
    "type": "cve",
    "cve_id": "CVE-2026-1",
    "title": "CVE-2026-1: title",
    "link": "https://nvd.nist.gov/vuln/detail/CVE-2026-1",
    "description": "FEED-BODY-MARK",
    "severity": "HIGH",
    "cvss_score": 8.1,
    "published": "2026-11-08",
    "raw": {"bulky": True},
    "fetched_from": "https://services.nvd.nist.gov",
}


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Path, None, None]:
    target = tmp_path / "ti"
    target.mkdir()
    (target / "config.json").write_text(
        json.dumps({"state_file": "state.json", "rss_feeds": [], "nvd": {"enabled": True}})
    )
    monkeypatch.setenv("THREAT_INTEL_DATA_DIR", str(target))
    get_settings.cache_clear()
    yield target
    get_settings.cache_clear()


def stub_sources(
    monkeypatch: pytest.MonkeyPatch, fetch: Callable[[], list[dict[str, Any]]]
) -> None:
    cls = feed_aggregator.FeedAggregator
    monkeypatch.setattr(cls, "fetch_rss_feeds", lambda self: [])
    monkeypatch.setattr(cls, "fetch_vendor_advisories", lambda self: [])
    monkeypatch.setattr(cls, "fetch_nvd_cves", lambda self: fetch())


async def collect() -> None:
    async with pipeline.collect_feeds():
        pass


async def test_fetch_stores_items_and_returns_ids(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, monkeypatch
) -> None:
    stub_sources(monkeypatch, lambda: [dict(RAW_ITEM)])
    response = await client.post(f"{BASE}/fetch")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"timestamp", "total_items", "summary", "items"}
    assert str(data_dir) not in response.text
    [item] = body["items"]
    stored = (await db_session.scalars(select(ThreatIntelItem))).one()
    assert item["id"] == str(stored.id)
    assert item["tlp"] == "clear"
    assert "raw" not in item and "dedupe_key" not in item
    assert (data_dir / "state.json").exists()

    listed = (await client.get(f"{BASE}/items")).json()
    assert listed["total"] == 1
    assert listed["items"] == body["items"]

    event = (
        await db_session.scalars(
            select(AuditEvent).where(AuditEvent.action == "threat_intel.fetch")
        )
    ).one()
    assert event.summary == {"total_items": 1, "new_items": 1}


async def test_refetch_updates_in_place(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, monkeypatch
) -> None:
    stub_sources(monkeypatch, lambda: [dict(RAW_ITEM), dict(RAW_ITEM)])
    first = (await client.post(f"{BASE}/fetch")).json()["items"]
    stub_sources(monkeypatch, lambda: [{**RAW_ITEM, "description": "updated"}])
    second = (await client.post(f"{BASE}/fetch")).json()["items"]
    assert [i["id"] for i in first] == [i["id"] for i in second]
    stored = (await db_session.scalars(select(ThreatIntelItem))).one()
    await db_session.refresh(stored)
    assert stored.description == "updated"


async def test_in_text_marking_is_stored_and_red_is_hidden_from_api_keys(
    client: AsyncClient, data_dir: Path, monkeypatch
) -> None:
    stub_sources(monkeypatch, lambda: [{**RAW_ITEM, "description": "TLP:RED"}])
    assert (await client.post(f"{BASE}/fetch")).json()["items"] == []
    assert (await client.get(f"{BASE}/items")).json() == {
        "items": [],
        "total": 0,
        "page": 1,
        "size": 50,
    }


async def fetch_failures(db: AsyncSession) -> list[dict[str, Any] | None]:
    found = await db.scalars(select(AuditEvent).where(AuditEvent.action == "threat_intel.fetch"))
    return [event.summary for event in found if event.outcome == "failed"]


async def test_storage_failure_does_not_mark_items_seen(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, monkeypatch
) -> None:
    stub_sources(monkeypatch, lambda: [dict(RAW_ITEM)])

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database down: FEED-BODY-MARK")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "store_items", broken)
        response = await client.post(f"{BASE}/fetch")
    assert response.status_code == 500
    assert set(response.json()) == {"detail"}
    assert "FEED-BODY-MARK" not in response.text
    assert await fetch_failures(db_session) == [{"reason": "internal_error", "status": 500}]
    assert not (data_dir / "state.json").exists()
    # The guard was released: nothing is stuck on 409.
    assert pipeline._FETCH_GUARD.acquire(blocking=False)
    pipeline._FETCH_GUARD.release()


async def test_commit_failure_does_not_mark_items_seen(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, monkeypatch
) -> None:
    """Seen-state first would lose these items for good."""
    stub_sources(monkeypatch, lambda: [dict(RAW_ITEM)])
    original = db_session.commit

    async def failing() -> None:
        if any(isinstance(row, ThreatIntelItem) for row in db_session.identity_map.values()):
            raise RuntimeError("commit failed")
        await original()

    with monkeypatch.context() as patch:
        patch.setattr(db_session, "commit", failing)
        response = await client.post(f"{BASE}/fetch")
    assert response.status_code == 500
    assert not (data_dir / "state.json").exists()
    assert (await client.post(f"{BASE}/fetch")).json()["total_items"] == 1
    assert (data_dir / "state.json").exists()


@pytest.mark.parametrize(
    ("stored", "refetched", "expected"),
    [
        ("TLP:RED", "plain", "red"),
        ("TLP:AMBER", "plain", "amber"),
        ("TLP:AMBER", "TLP:PURPLE", "amber"),
        ("TLP:PURPLE", "plain", None),
        ("TLP:GREEN", "plain", "green"),
        ("plain", "TLP:GREEN", "green"),
        ("plain", "TLP:PURPLE", None),
        ("TLP:PURPLE", "TLP:AMBER", "amber"),
        ("plain", "TLP:RED", "red"),
        ("plain", "other", "clear"),
    ],
)
async def test_refetch_may_tighten_but_never_loosen(
    client: AsyncClient,
    db_session: AsyncSession,
    data_dir: Path,
    monkeypatch,
    stored,
    refetched,
    expected,
) -> None:
    for text in (stored, refetched):
        stub_sources(monkeypatch, lambda text=text: [{**RAW_ITEM, "description": text}])
        assert (await client.post(f"{BASE}/fetch")).status_code == 200
    row = (await db_session.scalars(select(ThreatIntelItem))).one()
    await db_session.refresh(row)
    assert (row.description, row.tlp) == (refetched, expected)


@pytest.mark.parametrize("field", ["title", "description"])
async def test_continued_marking_is_not_stored_clear(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, monkeypatch, field
) -> None:
    stub_sources(monkeypatch, lambda: [{**RAW_ITEM, field: "TLP:CLEAR (PINK)/RED"}])
    assert (await client.post(f"{BASE}/fetch")).status_code == 200
    assert (await db_session.scalars(select(ThreatIntelItem))).one().tlp == "red"


@pytest.mark.parametrize("markings", [("plain", "TLP:RED"), ("TLP:RED", "plain")])
async def test_twins_in_one_fetch_take_the_tightest_marking(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, monkeypatch, markings
) -> None:
    stub_sources(monkeypatch, lambda: [{**RAW_ITEM, "description": m} for m in markings])
    await client.post(f"{BASE}/fetch")
    assert (await db_session.scalars(select(ThreatIntelItem))).one().tlp == "red"


@pytest.mark.parametrize(
    ("fetched_from", "tlp"),
    [("https://services.nvd.nist.gov", "clear"), ("https://evil.example", None), (None, None)],
)
async def test_item_from_another_host_is_unspecified(
    client: AsyncClient, data_dir: Path, monkeypatch, fetched_from, tlp
) -> None:
    item = {**RAW_ITEM, "fetched_from": fetched_from}
    stub_sources(monkeypatch, lambda: [item])
    [stored] = (await client.post(f"{BASE}/fetch")).json()["items"]
    assert stored["tlp"] == tlp
    assert "fetched_from" not in stored


async def test_rss_category_marking_reaches_the_stored_item(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, httpx_mock
) -> None:
    url = "https://partner.example/rss"
    feeds = [{"name": "Partner", "url": url, "tlp": "green"}]
    (data_dir / "config.json").write_text(
        json.dumps({"state_file": "state.json", "rss_feeds": feeds})
    )
    httpx_mock.add_response(
        url=url,
        text="<rss><channel><item><title>a</title><category>TLP:RED</category></item>"
        "<item><title>b</title><category>news</category></item></channel></rss>",
    )
    assert (await client.post(f"{BASE}/fetch")).status_code == 200
    stored = await db_session.scalars(select(ThreatIntelItem))
    assert {row.title: row.tlp for row in stored} == {"a": "red", "b": "green"}


async def test_fetch_does_not_block_the_event_loop(
    client: AsyncClient, data_dir: Path, monkeypatch
) -> None:
    """The fetch can only finish if the loop runs while it is in progress."""
    loop = asyncio.get_running_loop()
    loop_ran = threading.Event()
    results: list[bool] = []

    def waits_for_the_loop() -> list[dict[str, Any]]:
        loop.call_soon_threadsafe(loop_ran.set)
        results.append(loop_ran.wait(30))
        return []

    stub_sources(monkeypatch, waits_for_the_loop)
    assert (await client.post(f"{BASE}/fetch")).status_code == 200
    assert results == [True]


async def test_concurrent_fetch_is_409(client: AsyncClient, data_dir: Path, monkeypatch) -> None:
    started, release = threading.Event(), threading.Event()
    calls = 0

    def blocked() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(5)
        return []

    stub_sources(monkeypatch, blocked)
    first = asyncio.create_task(client.post(f"{BASE}/fetch"))
    try:
        await asyncio.to_thread(started.wait, 5)
        # The shared test session is idle here: the first request is in its thread.
        with pytest.raises(pipeline.ThreatIntelError) as excinfo:
            await collect()
        assert excinfo.value.status_code == 409
    finally:
        release.set()
    assert (await first).status_code == 200
    assert calls == 1
    assert (await client.post(f"{BASE}/fetch")).status_code == 200


async def test_second_request_gets_a_clear_409(client: AsyncClient, data_dir: Path) -> None:
    assert pipeline._FETCH_GUARD.acquire(blocking=False)
    try:
        response = await client.post(f"{BASE}/fetch")
    finally:
        pipeline._FETCH_GUARD.release()
    assert response.status_code == 409
    assert response.json() == {"detail": "A feed fetch is already in progress."}


async def test_cancelled_fetch_keeps_the_guard_until_its_thread_ends(
    data_dir: Path, monkeypatch
) -> None:
    started, release = threading.Event(), threading.Event()

    def blocked() -> list[dict[str, Any]]:
        started.set()
        release.wait(5)
        return []

    stub_sources(monkeypatch, blocked)
    task = asyncio.create_task(collect())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(pipeline.ThreatIntelError):  # the thread still owns the state file
        await collect()
    release.set()
    for _ in range(100):
        if pipeline._FETCH_GUARD.acquire(blocking=False):
            pipeline._FETCH_GUARD.release()
            return
        await asyncio.sleep(0.02)
    pytest.fail("guard was never released")


SLOW_URL = "https://slow.example/rss"
NEXT_URL = "https://next.example/rss"
#: Keeps feedparser in one regex for minutes.
SLOW_FEED = (
    b'<rss><channel><item><title>x</title><description>&lt;p style="'
    + b" " * 400_000
    + b'"&gt;</description></item></channel></rss>'
)
NEXT_FEED = "<rss><channel><item><title>Next</title></item></channel></rss>"


async def wait_for(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


def guard_is_free() -> bool:
    if free := pipeline._FETCH_GUARD.acquire(blocking=False):
        pipeline._FETCH_GUARD.release()
    return free


@pytest.fixture
def slow_feeds(data_dir: Path, httpx_mock: HTTPXMock) -> HTTPXMock:
    """A feed that keeps the real parser busy, then one that must not be read."""
    feeds = [{"name": "Slow", "url": SLOW_URL}, {"name": "Next", "url": NEXT_URL}]
    (data_dir / "config.json").write_text(
        json.dumps({"state_file": "state.json", "rss_feeds": feeds})
    )
    httpx_mock.add_response(url=SLOW_URL, content=SLOW_FEED)
    httpx_mock.add_response(url=NEXT_URL, text=NEXT_FEED, is_optional=True)
    return httpx_mock


@pytest.mark.skipif(sys.platform != "linux", reason="the parser's limits are Linux's")
@pytest.mark.parametrize("through", ["collect_feeds", "route", "timeout"])
async def test_giving_up_kills_the_parser_and_saves_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    data_dir: Path,
    slow_feeds: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
    through: str,
) -> None:
    async def timed() -> None:
        async with asyncio.timeout(1.5):
            await collect()

    request: Any = client.post(f"{BASE}/fetch") if through == "route" else collect()
    if through == "timeout":
        request.close()
        request = timed()
    task = asyncio.create_task(request)
    await wait_for(lambda: feed_sandbox._running)
    [child] = feed_sandbox._running
    if through != "timeout":
        task.cancel()
    with pytest.raises(TimeoutError if through == "timeout" else asyncio.CancelledError):
        await task
    started = time.monotonic()
    await wait_for(guard_is_free)
    assert time.monotonic() - started < 3  # Not the parser's deadline.

    assert child.returncode == -signal.SIGKILL  # Killed, and reaped.
    assert not feed_sandbox._running
    assert [str(r.url) for r in slow_feeds.get_requests()] == [SLOW_URL]
    assert sorted(path.name for path in data_dir.iterdir()) == ["config.json"]
    assert (await db_session.scalars(select(ThreatIntelItem))).all() == []
    assert "Abandoned feed fetch failed" not in caplog.text

    # Nothing was marked seen: the next run returns everything.
    slow_feeds.add_response(url=SLOW_URL, text=NEXT_FEED.replace("Next", "Slow"))
    body = (await client.post(f"{BASE}/fetch")).json()
    assert {item["title"] for item in body["items"]} == {"Slow", "Next"}


async def test_giving_up_before_the_aggregator_exists_reads_no_feed(
    data_dir: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = threading.Event(), threading.Event()
    resolve = pipeline.resolve_paths

    def blocked(**kwargs: Any) -> tuple[Path, Path]:
        started.set()
        release.wait(5)
        return resolve(**kwargs)

    (data_dir / "config.json").write_text(json.dumps({"rss_feeds": [{"url": NEXT_URL}]}))
    monkeypatch.setattr(pipeline, "resolve_paths", blocked)
    task = asyncio.create_task(collect())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await wait_for(guard_is_free)
    assert httpx_mock.get_requests() == []
    assert sorted(path.name for path in data_dir.iterdir()) == ["config.json"]


async def test_normal_run_through_the_parser_saves_state(
    client: AsyncClient, data_dir: Path, httpx_mock: HTTPXMock
) -> None:
    (data_dir / "config.json").write_text(
        json.dumps({"state_file": "state.json", "rss_feeds": [{"url": NEXT_URL}]})
    )
    httpx_mock.add_response(url=NEXT_URL, text=NEXT_FEED, is_reusable=True)
    assert (await client.post(f"{BASE}/fetch")).json()["total_items"] == 1
    assert len(json.loads((data_dir / "state.json").read_text())["seen_items"]) == 1
    assert (await client.post(f"{BASE}/fetch")).json()["total_items"] == 0


@pytest.mark.parametrize("config", ["{not json", None])
async def test_configuration_errors_do_not_leak_paths(
    client: AsyncClient, data_dir: Path, monkeypatch, config
) -> None:
    if config is None:

        def deny(*_args: object, **_kwargs: object) -> None:
            raise PermissionError(13, "Permission denied", str(data_dir))

        monkeypatch.setattr(Path, "mkdir", deny)
    else:
        (data_dir / "config.json").write_text(config)
    response = await client.post(f"{BASE}/fetch")
    assert response.status_code == 500
    assert str(data_dir) not in response.text
    if config is None:
        assert "THREAT_INTEL_DATA_DIR" in response.json()["detail"]


@pytest.mark.parametrize(
    ("config", "named"),
    [
        ("[]", "top level"),
        ('{"rss_feeds": [{}]}', "url"),
        ('{"rss_feeds": ["x"]}', "entry 1"),
        ('{"rss_feeds": null}', "rss_feeds"),
    ],
)
async def test_malformed_configuration_is_clear_and_audited(
    client: AsyncClient, db_session: AsyncSession, data_dir: Path, config: str, named: str
) -> None:
    (data_dir / "config.json").write_text(config)
    response = await client.post(f"{BASE}/fetch")
    assert response.status_code == 500
    assert named in response.json()["detail"]
    assert await fetch_failures(db_session) == [{"reason": "config_invalid", "status": 500}]
    assert pipeline._FETCH_GUARD.acquire(blocking=False)
    pipeline._FETCH_GUARD.release()


async def test_items_require_admin(app: FastAPI, client: AsyncClient) -> None:
    async with non_admin_client(app) as user:
        assert (await user.get(f"{BASE}/items")).status_code == 403
        assert (await user.post(f"{BASE}/fetch")).status_code == 403
