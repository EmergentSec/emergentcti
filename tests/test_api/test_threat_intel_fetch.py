"""Feed fetch: off the event loop, single-flight, persisted, no server paths."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cti.core.config import get_settings
from cti.models.audit import AuditEvent
from cti.models.threat_intel import ThreatIntelItem
from cti.services.threat_intel import feed_aggregator, pipeline
from tests.policy_helpers import non_admin_client

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from fastapi import FastAPI
    from httpx import AsyncClient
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


async def test_storage_failure_does_not_mark_items_seen(
    client: AsyncClient, data_dir: Path, monkeypatch
) -> None:
    stub_sources(monkeypatch, lambda: [dict(RAW_ITEM)])

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(pipeline, "store_items", broken)
    with pytest.raises(RuntimeError):
        await client.post(f"{BASE}/fetch")
    assert not (data_dir / "state.json").exists()
    monkeypatch.undo()
    # The guard was released: nothing is stuck on 409.
    assert pipeline._FETCH_GUARD.acquire(blocking=False)
    pipeline._FETCH_GUARD.release()


async def test_fetch_does_not_block_the_event_loop(
    client: AsyncClient, data_dir: Path, monkeypatch
) -> None:
    def slow() -> list[dict[str, Any]]:
        time.sleep(0.5)
        return []

    stub_sources(monkeypatch, slow)
    fetching = asyncio.create_task(client.post(f"{BASE}/fetch"))
    worst = 0.0
    while not fetching.done():
        before = time.perf_counter()
        await asyncio.sleep(0.01)
        worst = max(worst, time.perf_counter() - before)
    assert (await fetching).status_code == 200
    assert worst < 0.3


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


async def test_items_require_admin(app: FastAPI, client: AsyncClient) -> None:
    async with non_admin_client(app) as user:
        assert (await user.get(f"{BASE}/items")).status_code == 403
        assert (await user.post(f"{BASE}/fetch")).status_code == 403
