"""Feed ingestion bounds and secret handling, with no live network calls."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import httpx
import pytest

from cti.services.threat_intel.feed_aggregator import FeedAggregator

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_httpx import HTTPXMock


def aggregator(tmp_path: Path, **config: object) -> FeedAggregator:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"state_file": str(tmp_path / "state.json"), **config}))
    return FeedAggregator(str(path))


def test_bad_feed_does_not_abort_good_feed(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    bad = "https://example.test/bad.xml"
    good = "https://example.test/good.xml"
    feed = aggregator(
        tmp_path,
        rss_feeds=[{"name": "bad", "url": bad}, {"name": "good", "url": good}],
    )
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=bad)
    httpx_mock.add_response(
        url=good,
        text="<rss><channel><item><title>Good item</title><link>https://example.test/1</link></item></channel></rss>",
    )

    report = feed.aggregate()

    assert [item["title"] for item in report["items"]] == ["Good item"]
    assert len(httpx_mock.get_requests()) == 2


def test_bad_nvd_configuration_does_not_abort_other_sources(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    url = "https://example.test/good.xml"
    feed = aggregator(
        tmp_path,
        rss_feeds=[{"url": url}],
        nvd={"enabled": True, "days_back": "invalid"},
    )
    httpx_mock.add_response(
        url=url, text="<rss><channel><item><title>Good</title></item></channel></rss>"
    )

    report = feed.aggregate()

    assert [item["title"] for item in report["items"]] == ["Good"]
    assert len(httpx_mock.get_requests()) == 1


def test_feed_rejects_non_http_urls_and_oversized_responses(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    large = "https://example.test/large.xml"
    feed = aggregator(
        tmp_path,
        rss_feeds=[{"url": "file:///etc/passwd"}, {"url": large}],
    )
    httpx_mock.add_response(url=large, content=b"x" * (feed.MAX_RESPONSE_BYTES + 1))

    assert feed.fetch_rss_feeds() == []
    assert [str(request.url) for request in httpx_mock.get_requests()] == [large]


def test_feed_redirects_are_bounded(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/loop.xml"
    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    for _ in range(feed.MAX_REDIRECTS + 1):
        httpx_mock.add_response(url=url, status_code=302, headers={"Location": url})

    assert feed.fetch_rss_feeds() == []
    assert len(httpx_mock.get_requests()) == feed.MAX_REDIRECTS + 1


def test_state_replace_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = aggregator(tmp_path)
    feed.state_file.write_text('{"seen_items": {"old": "value"}}')

    def fail_replace(source: object, target: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("cti.services.threat_intel.feed_aggregator.os.replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        feed._save_state()
    assert json.loads(feed.state_file.read_text()) == {"seen_items": {"old": "value"}}
    assert list(tmp_path.glob("*.tmp")) == []


def test_nvd_key_never_reaches_errors_logs_or_saved_report(
    tmp_path: Path, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    key = "nvd-secret-test-98765"
    feed = aggregator(tmp_path, nvd={"enabled": True, "api_key": key})
    nvd_url = "https://services.nvd.nist.gov/rest/json/cves/2.0"
    httpx_mock.add_exception(
        httpx.ConnectError(f"connection failed: {key}"), url=re.compile(f"^{re.escape(nvd_url)}")
    )

    report = feed.aggregate()
    output = tmp_path / "report.json"
    feed.save_json_report(report, str(output))

    assert key not in caplog.text
    assert key not in str(report)
    assert key not in output.read_text()


def test_nvd_key_reflected_in_response_is_redacted(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "nvd-secret-test-98765"
    feed = aggregator(tmp_path, nvd={"enabled": True, "api_key": key})
    monkeypatch.setattr("cti.services.threat_intel.feed_aggregator.time.sleep", lambda _: None)
    httpx_mock.add_response(
        url=re.compile("^https://services.nvd.nist.gov/rest/json/cves/2.0"),
        json={
            "vulnerabilities": [
                {"cve": {"id": "CVE-2026-1234", "descriptions": [{"lang": "en", "value": key}]}}
            ]
        },
    )
    report = feed.aggregate()
    output = tmp_path / "report.json"
    feed.save_json_report(report, str(output))
    text_output = tmp_path / "report.txt"
    feed.save_human_readable(report, str(text_output))
    assert key not in str(report)
    assert key not in output.read_text()
    assert key not in text_output.read_text()


def test_nvd_key_is_not_forwarded_to_redirected_host(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "nvd-secret-test-98765"
    feed = aggregator(tmp_path, nvd={"enabled": True, "api_key": key})
    monkeypatch.setattr("cti.services.threat_intel.feed_aggregator.time.sleep", lambda _: None)
    httpx_mock.add_response(
        url=re.compile("^https://services.nvd.nist.gov/rest/json/cves/2.0"),
        status_code=302,
        headers={"Location": "https://other.example.test/cves"},
    )
    httpx_mock.add_response(url="https://other.example.test/cves", json={"vulnerabilities": []})

    assert feed.fetch_nvd_cves() == []
    requests = httpx_mock.get_requests()
    assert requests[0].headers["apiKey"] == key
    assert "apiKey" not in requests[1].headers
