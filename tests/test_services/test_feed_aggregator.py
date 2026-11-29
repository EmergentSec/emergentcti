"""Feed ingestion bounds and secret handling, with no live network calls."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from cti.services.threat_intel.feed_aggregator import FeedAggregator

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from pytest_httpx import HTTPXMock


NVD_URL = re.compile("^https://services.nvd.nist.gov/rest/json/cves/2.0")
MSRC_RSS = "https://api.msrc.microsoft.com/update-guide/rss"
MSRC_CVE = "https://api.msrc.microsoft.com/sug/v2.0/en-US/vulnerability/"
#: Long enough that a missing deadline is unmistakable; never actually waited for.
STALL_SECONDS = 8.0
PROMPT_SECONDS = 3.0


class BodyStream(httpx.AsyncByteStream):
    """Yields ``chunks`` of ``(delay, data)`` and counts how many were read."""

    def __init__(self, chunks: list[tuple[float, bytes]]) -> None:
        self.chunks = chunks
        self.read = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for delay, data in self.chunks:
            await asyncio.sleep(delay)
            self.read += 1
            yield data


def rss(*titles: str) -> str:
    items = "".join(f"<item><title>{title}</title></item>" for title in titles)
    return f"<rss><channel>{items}</channel></rss>"


def short_deadline(feed: FeedAggregator) -> None:
    feed.FETCH_TIMEOUT_SECONDS = 0.1
    # Keep the outer bound out of the way: the deadline itself must interrupt.
    feed.FETCH_ABANDON_GRACE_SECONDS = STALL_SECONDS


PUBLIC, PRIVATE = "93.184.215.14", "10.1.2.3"


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Name resolution without a network: every unlisted name is public."""
    table: dict[str, list[str]] = {}

    def resolve(host: str) -> list[str]:
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            return table.get(host, [PUBLIC])

    monkeypatch.setattr(FeedAggregator, "_resolve", staticmethod(resolve))
    return table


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


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.test/feed"])
def test_feed_rejects_non_http_urls(tmp_path: Path, httpx_mock: HTTPXMock, url: str) -> None:
    feed = aggregator(tmp_path)
    with pytest.raises(ValueError, match="HTTP or HTTPS"):
        feed._fetch_bytes(url)
    assert httpx_mock.get_requests() == []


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


@pytest.mark.parametrize(
    ("url", "config"),
    [
        (
            "https://example.test/feed",
            {"rss_feeds": [{"url": "https://example.test/feed"}]},
        ),
        (MSRC_RSS, {"vendors": [{"name": "Microsoft"}]}),
        (
            "https://sec.cloudapps.cisco.com/security/center/events.x?mode=rssfeed",
            {"vendors": [{"name": "Cisco"}]},
        ),
    ],
    ids=["rss", "microsoft", "cisco"],
)
@pytest.mark.parametrize("content_type", [None, "application/rss+xml; charset=utf-8"])
def test_path_valued_feed_body_is_never_opened(
    tmp_path: Path,
    httpx_mock: HTTPXMock,
    url: str,
    config: dict[str, Any],
    content_type: str | None,
) -> None:
    local = tmp_path / "private.xml"
    local.write_text(rss("LOCAL SECRET"))
    feed = aggregator(tmp_path, **config)
    headers = {"Content-Type": content_type} if content_type else {}
    httpx_mock.add_response(url=url, content=str(local).encode(), headers=headers)

    assert feed.aggregate()["items"] == []


def test_http_charset_is_passed_to_feedparser(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/feed"
    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    title = "Привет"
    body = f"<rss><channel><item><title>{title}</title></item></channel></rss>"
    httpx_mock.add_response(
        url=url,
        content=body.encode("koi8-r"),
        headers={"Content-Type": "application/rss+xml; charset=koi8-r"},
    )

    assert feed.fetch_rss_feeds()[0]["title"] == title


@pytest.mark.parametrize("declared_length", [False, True])
def test_size_cap_rejects_a_valid_feed(
    tmp_path: Path, httpx_mock: HTTPXMock, declared_length: bool
) -> None:
    url = "https://example.test/large.xml"
    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    feed.MAX_RESPONSE_BYTES = 80
    valid_feed = b"<rss><channel><item><title>Must not appear</title></item></channel></rss>"
    if declared_length:
        body = valid_feed
        headers = {"Content-Length": "1000"}
    else:
        body = valid_feed + b" " * 100
        headers = {"Content-Length": "1"}
    httpx_mock.add_response(url=url, content=body, headers=headers)

    assert feed.fetch_rss_feeds() == []


def test_oversized_stream_is_abandoned_at_the_cap(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/endless.xml"
    feed = aggregator(tmp_path)
    feed.MAX_RESPONSE_BYTES = 100
    body = BodyStream([(0, b"x" * 60)] * 50)
    httpx_mock.add_response(url=url, stream=body)

    with pytest.raises(ValueError, match="size limit"):
        feed._fetch_bytes(url)
    assert body.read == 2


@pytest.mark.parametrize("encoding", ["gzip", "GZIP", "gzip, gzip", "br", "identity, gzip"])
def test_content_encoding_is_rejected_before_reading_the_body(
    tmp_path: Path, httpx_mock: HTTPXMock, encoding: str
) -> None:
    url = "https://example.test/compressed.xml"
    feed = aggregator(tmp_path)
    body = BodyStream([(0, b"never read")])
    httpx_mock.add_response(url=url, stream=body, headers={"Content-Encoding": encoding})

    with pytest.raises(ValueError, match="Encoded feed response"):
        feed._fetch_bytes(url)
    assert body.read == 0
    request = httpx_mock.get_request()
    assert request is not None
    assert request.headers["Accept-Encoding"] == "identity"


def test_identity_encoding_is_accepted(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/feed"
    httpx_mock.add_response(url=url, content=b"ok", headers={"Content-Encoding": "Identity"})
    assert aggregator(tmp_path)._fetch_bytes(url) == b"ok"


def test_identity_is_still_requested_after_a_cross_origin_redirect(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(
        url="https://example.test/a", status_code=302, headers={"Location": "https://b.test/"}
    )
    httpx_mock.add_response(url="https://b.test/", content=b"ok")
    aggregator(tmp_path)._fetch_bytes("https://example.test/a")
    assert [r.headers["Accept-Encoding"] for r in httpx_mock.get_requests()] == ["identity"] * 2


@pytest.mark.parametrize(
    "chunks",
    [
        [(STALL_SECONDS, b"x")],
        [(0, b"x"), (STALL_SECONDS, b"x")],
        # Every read is far quicker than the deadline; only their sum exceeds it.
        [(0.02, b"x")] * int(STALL_SECONDS / 0.02),
    ],
    ids=["first-byte", "blocked-read", "slow-drip"],
)
def test_total_deadline_interrupts_a_slow_body(
    tmp_path: Path, httpx_mock: HTTPXMock, chunks: list[tuple[float, bytes]]
) -> None:
    url = "https://example.test/slow.xml"
    feed = aggregator(tmp_path)
    short_deadline(feed)
    httpx_mock.add_response(url=url, stream=BodyStream(chunks))

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        feed._fetch_bytes(url)
    assert time.monotonic() - started < PROMPT_SECONDS


def test_total_deadline_covers_the_whole_redirect_chain(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    url = "https://example.test/hop"
    feed = aggregator(tmp_path)
    short_deadline(feed)
    feed.MAX_REDIRECTS = 1000

    async def slow_hop(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        return httpx.Response(302, headers={"Location": url})

    httpx_mock.add_callback(slow_hop, url=url, is_reusable=True)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        feed._fetch_bytes(url)
    assert time.monotonic() - started < PROMPT_SECONDS


def test_each_network_operation_is_bounded_too(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/feed"
    httpx_mock.add_response(url=url, content=b"ok")
    aggregator(tmp_path)._fetch_bytes(url, timeout=7.0)
    request = httpx_mock.get_request()
    assert request is not None
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 7.0)


def test_uninterruptible_dns_lookup_is_abandoned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolver thread cannot be cancelled, and closing an event loop joins it."""
    feed = aggregator(tmp_path)
    feed.FETCH_TIMEOUT_SECONDS = 0.1
    feed.FETCH_ABANDON_GRACE_SECONDS = 0.1

    def stuck(*args: object, **kwargs: object) -> list[Any]:
        time.sleep(STALL_SECONDS / 2)
        raise socket.gaierror("unresolvable")

    monkeypatch.setattr(socket, "getaddrinfo", stuck)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        feed._fetch_bytes("http://example.test/")
    assert time.monotonic() - started < PROMPT_SECONDS


async def test_fetch_works_while_the_calling_thread_runs_an_event_loop(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    url = "https://example.test/feed"
    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    httpx_mock.add_response(url=url, text=rss("Works"))
    assert [item["title"] for item in feed.fetch_rss_feeds()] == ["Works"]


@pytest.mark.parametrize(
    "content",
    [
        b"{}",
        b"[]",
        b"null",
        b'{"seen_items": null}',
        b'{"seen_items": []}',
        b"\xff\xfe",
        b"{not json",
        b"[" * 100_000,
    ],
    ids=["empty", "list", "null", "null-seen", "list-seen", "utf8", "syntax", "nesting"],
)
def test_unusable_state_file_is_recovered(
    tmp_path: Path, httpx_mock: HTTPXMock, content: bytes
) -> None:
    url = "https://example.test/feed"
    (tmp_path / "state.json").write_bytes(content)
    httpx_mock.add_response(url=url, text=rss("New"))

    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    assert feed.state == {"seen_items": {}, "last_run": None}
    assert feed.aggregate()["total_items"] == 1
    assert len(json.loads(feed.state_file.read_text())["seen_items"]) == 1


def test_state_file_that_cannot_be_read_is_not_treated_as_corrupt(tmp_path: Path) -> None:
    # Starting fresh would overwrite a state file that may be intact.
    (tmp_path / "state.json").mkdir()
    with pytest.raises(OSError, match="directory"):
        aggregator(tmp_path)


def test_saving_state_keeps_the_file_mode(tmp_path: Path) -> None:
    feed = aggregator(tmp_path)
    previous = os.umask(0o022)
    try:
        feed._save_state()
        assert feed.state_file.stat().st_mode & 0o777 == 0o644
        feed.state_file.chmod(0o640)
        feed._save_state()
    finally:
        os.umask(previous)
    assert feed.state_file.stat().st_mode & 0o777 == 0o640


def test_aggregate_saves_state_by_default(tmp_path: Path) -> None:
    feed = aggregator(tmp_path)
    feed.aggregate()
    assert feed.state_file.exists()


def test_deferred_state_is_saved_only_by_commit(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    url = "https://example.test/feed"
    httpx_mock.add_response(url=url, text=rss("New"), is_reusable=True)

    # Nothing committed, as when storing the items failed: they come back.
    for _ in range(2):
        feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
        assert feed.aggregate(save_state=False)["total_items"] == 1
        assert not feed.state_file.exists()

    feed.commit_state()
    assert aggregator(tmp_path, rss_feeds=[{"url": url}]).aggregate()["total_items"] == 0


def test_overriding_save_state_still_defers_it(tmp_path: Path) -> None:
    """The pipeline's subclass on iamfuntime/pr44-approval, verbatim."""

    class _DeferredStateAggregator(FeedAggregator):
        def _save_state(self) -> None:
            return None

        def commit_state(self) -> None:
            super()._save_state()

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"state_file": str(tmp_path / "state.json")}))
    feed = _DeferredStateAggregator(str(path))
    feed.aggregate()
    assert not feed.state_file.exists()
    feed.commit_state()
    assert feed.state_file.exists()


def test_malformed_items_do_not_abort_sort_or_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = aggregator(tmp_path)
    deep: Any = "leaf"
    for _ in range(5000):
        deep = {"a": deep}
    items: list[Any] = [
        {"source": ["x"], "type": None, "title": "bad", "published": None, "severity": []},
        {"source": "feed", "type": "feed", "title": "good", "published": "2026-11-01"},
        {"title": "deep", "raw": deep},
        {"title": "lone \ud800 surrogate", "cvss_score": float("nan")},
        None,
    ]
    monkeypatch.setattr(feed, "fetch_rss_feeds", lambda: items)

    try:
        report = feed.aggregate(save_state=False)
    except RecursionError:
        # pytest takes minutes to render a recursion traceback over nested data.
        report = None
    assert report is not None, "deep nesting aborted the aggregation"
    by_title = {item["title"]: item for item in report["items"]}
    assert set(by_title) == {"bad", "good", "deep", "lone ? surrogate"}
    assert by_title["bad"]["severity"] == "UNKNOWN"
    assert by_title["bad"]["published"] == ""
    assert by_title["lone ? surrogate"]["cvss_score"] is None
    # An absent severity stays absent, as before.
    assert "severity" not in by_title["good"]
    assert report["summary"]["by_severity"] == {"UNKNOWN": 1, "N/A": 3}
    feed.save_json_report(report, str(tmp_path / "report.json"))
    feed.save_human_readable(report, str(tmp_path / "report.txt"))


def test_malformed_feed_entry_does_not_hide_later_entries(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.test/feed"
    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    httpx_mock.add_response(url=url, text=rss("bad", "good"))
    generate = feed._generate_item_id

    def fail_for_bad(item: dict[str, Any]) -> str:
        if item["title"] == "bad":
            raise TypeError("malformed")
        return generate(item)

    monkeypatch.setattr(feed, "_generate_item_id", fail_for_bad)
    assert [item["title"] for item in feed.fetch_rss_feeds()] == ["good"]


def test_vendor_item_ids_ignore_the_updated_date(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    # IDs already in state files must not change, or seen advisories return.
    feed = aggregator(tmp_path, vendors=[{"name": "Cisco"}])
    httpx_mock.add_response(
        text='<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title>'
        "<updated>2026-11-01T00:00:00Z</updated></entry></feed>"
    )
    assert feed.fetch_vendor_advisories()[0]["published"] == ""


def test_feed_failure_log_names_source_and_status(
    tmp_path: Path, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    url = "https://example.test/error"
    feed = aggregator(tmp_path, rss_feeds=[{"name": "Known feed", "url": url}])
    httpx_mock.add_response(url=url, status_code=503)

    feed.fetch_rss_feeds()
    assert "Error fetching Known feed: HTTPStatusError HTTP 503" in caplog.text


def test_feed_failure_log_redacts_the_nvd_key(
    tmp_path: Path, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    key = "nvd-secret-test-98765"
    url = f"https://example.test/error?apiKey={key}"
    feed = aggregator(tmp_path, nvd={"api_key": key}, rss_feeds=[{"url": url}])
    httpx_mock.add_response(url=url, status_code=404)

    feed.fetch_rss_feeds()
    assert "apiKey=[REDACTED]: HTTPStatusError HTTP 404" in caplog.text
    assert key not in caplog.text


@pytest.mark.parametrize(
    ("key", "in_url"),
    [
        ("nvd-secret-test-98765", "nvd-secret-test-98765"),
        ("nvd-secret-test-98765", "nvd%2Dsecret%2dtest-98765"),
        ("nvd/secret+test=98765", "nvd%2Fsecret%2btest=98765"),
        ("nvd secret test 98765", "nvd+secret%20test+98765"),
    ],
)
def test_httpx_request_logs_redact_nvd_key_in_urls(
    tmp_path: Path,
    httpx_mock: HTTPXMock,
    caplog: pytest.LogCaptureFixture,
    key: str,
    in_url: str,
) -> None:
    url = f"https://example.test/feed?apiKey={in_url}"
    feed = aggregator(tmp_path, nvd={"api_key": key}, rss_feeds=[{"url": url}])
    httpx_mock.add_response(status_code=302, headers={"Location": f"/next?key={in_url}"})
    httpx_mock.add_response(text=rss("Safe"))

    with caplog.at_level(logging.DEBUG):
        report = feed.aggregate()
    assert [item["title"] for item in report["items"]] == ["Safe"]
    messages = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert len(messages) == 2
    assert all("[REDACTED]" in message for message in messages)
    for secret in (key, in_url):
        assert secret not in caplog.text
        assert secret not in json.dumps(report)


@pytest.mark.parametrize("name", ["httpcore.connection", "httpcore.http11", "httpcore.proxy"])
def test_httpcore_debug_logs_redact_the_nvd_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    key = "nvd-secret-test-98765"
    aggregator(tmp_path, nvd={"api_key": key})
    with caplog.at_level(logging.DEBUG):
        logging.getLogger(name).debug("response headers %r", [(b"Location", f"/?k={key}")])
    assert key not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_save_json_report_redacts_direct_caller_input(tmp_path: Path) -> None:
    key = "nvd-secret-test-98765"
    feed = aggregator(tmp_path, nvd={"api_key": key})
    output = tmp_path / "direct-report.json"

    feed.save_json_report({"items": [{"description": key}]}, str(output))
    assert key not in output.read_text()
    assert "[REDACTED]" in output.read_text()


def test_malformed_nvd_entry_does_not_hide_later_cve(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = aggregator(tmp_path, nvd={"enabled": True, "api_key": "test-key"})
    monkeypatch.setattr("cti.services.threat_intel.feed_aggregator.time.sleep", lambda _: None)

    def cve(number: int, **fields: Any) -> dict[str, Any]:
        return {"cve": {"id": f"CVE-2026-{number}", "published": "2026-11-01", **fields}}

    def score(version: str, **data: Any) -> dict[str, Any]:
        return {"metrics": {version: [{"cvssData": data}]}}

    entries = [
        None,
        {"cve": {"metrics": {}}},
        {"cve": {"id": ["CVE-2026-1"]}},
        cve(1001, published=None),
        cve(1002, **score("cvssMetricV31", baseSeverity=["X"], baseScore="9")),
        cve(1003, metrics={"cvssMetricV31": []}),
        cve(1004, metrics=None, descriptions=None),
        cve(1005, **score("cvssMetricV2", baseScore=None)),
        cve(1006, descriptions=["x", {"lang": "en", "value": 3}]),
        cve(1007, **score("cvssMetricV31", baseSeverity="HIGH", baseScore=8.1)),
        cve(1008, **score("cvssMetricV2", baseScore=5.0)),
    ]
    httpx_mock.add_response(url=NVD_URL, json={"vulnerabilities": entries})

    items = {item["cve_id"]: item for item in feed.aggregate(save_state=False)["items"]}
    assert sorted(items) == [f"CVE-2026-{n}" for n in range(1001, 1009)]
    severities = [items[f"CVE-2026-{n}"]["severity"] for n in range(1001, 1009)]
    assert severities == ["UNKNOWN"] * 6 + ["HIGH", "MEDIUM"]
    assert items["CVE-2026-1007"]["cvss_score"] == 8.1
    assert items["CVE-2026-1002"]["cvss_score"] is None


def test_msrc_lookups_share_a_budget_and_skip_seen_items(
    tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    feed = aggregator(tmp_path, vendors=[{"name": "Microsoft", "enabled": True}])
    feed.MSRC_LOOKUP_BUDGET_SECONDS = 0.2
    feed.FETCH_ABANDON_GRACE_SECONDS = STALL_SECONDS
    numbers = [f"CVE-2026-{n}" for n in range(1001, 1011)]
    body = "".join(f"<item><guid>{n}</guid><title>{n}</title></item>" for n in numbers)
    httpx_mock.add_response(
        url=MSRC_RSS, text=f"<rss><channel>{body}</channel></rss>", is_reusable=True
    )

    async def slow_details(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(STALL_SECONDS)
        return httpx.Response(200, json={"severity": "critical"})

    httpx_mock.add_callback(slow_details, url=f"{MSRC_CVE}{numbers[0]}")
    started = time.monotonic()
    assert [item["title"] for item in feed.fetch_vendor_advisories()] == numbers
    assert time.monotonic() - started < PROMPT_SECONDS
    assert len(httpx_mock.get_requests()) == 2

    # Seen now: no lookups, although the budget of this run is untouched.
    assert feed.fetch_vendor_advisories() == []
    assert len(httpx_mock.get_requests()) == 3


def test_msrc_lookup_sets_the_severity(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    feed = aggregator(tmp_path, vendors=[{"name": "Microsoft"}])
    httpx_mock.add_response(url=MSRC_RSS, text=rss("Fix for CVE-2026-1001 now"))
    httpx_mock.add_response(
        url=f"{MSRC_CVE}CVE-2026-1001", json={"severity": "Important", "baseScore": "7.5"}
    )
    (item,) = feed.fetch_vendor_advisories()
    assert (item["severity"], item["cvss_score"]) == ("HIGH", 7.5)


# ── Where a response came from ─────────────────────────────────────────────

SHIPPED = "https://feed.example/rss"


def redirect(mock: HTTPXMock, url: str, location: str) -> None:
    mock.add_response(url=url, status_code=302, headers={"Location": location})


def test_items_name_the_origin_that_served_them(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    feed = aggregator(
        tmp_path, rss_feeds=[{"name": n, "url": f"https://u:p@{n}.example:8443/?k=1"} for n in "ab"]
    )
    for name in "ab":
        redirect(httpx_mock, f"https://u:p@{name}.example:8443/?k=1", "https://c.example/rss")
    httpx_mock.add_response(url="https://c.example/rss", text=rss("A"))
    httpx_mock.add_response(url="https://c.example/rss", text=rss("B"))
    report = feed.aggregate(save_state=False)
    assert {i["fetched_from"] for i in report["items"]} == {"https://c.example"}


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        (SHIPPED, "https://feed.example"),
        ("https://feed.example:443/rss", "https://feed.example"),
        ("https://u:S3CRET@feed.example:8443/rss?token=S3CRET", "https://feed.example:8443"),
        ("http://FEED.example/rss", "http://feed.example"),
    ],
)
def test_origin_holds_no_credentials(
    tmp_path: Path, httpx_mock: HTTPXMock, url: str, origin: str
) -> None:
    httpx_mock.add_response(text=rss("A"))
    report = aggregator(tmp_path, rss_feeds=[{"url": url}]).aggregate(save_state=False)
    assert [i["fetched_from"] for i in report["items"]] == [origin]


def test_vendor_and_nvd_items_name_their_origin(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cti.services.threat_intel.feed_aggregator.time.sleep", lambda _: None)
    feed = aggregator(tmp_path, nvd={"enabled": True}, vendors=[{"name": "Cisco"}])
    httpx_mock.add_response(
        url=NVD_URL, json={"vulnerabilities": [{"cve": {"id": "CVE-2026-1234"}}]}
    )
    cisco = "https://sec.cloudapps.cisco.com/security/center/events.x?mode=rssfeed"
    redirect(httpx_mock, cisco, "https://elsewhere.example/rss")
    httpx_mock.add_response(url="https://elsewhere.example/rss", text=rss("C"))
    report = feed.aggregate(save_state=False)
    assert {i["source"]: i["fetched_from"] for i in report["items"]} == {
        "NVD": "https://services.nvd.nist.gov",
        "Cisco": "https://elsewhere.example",
    }


def test_msrc_lookup_from_another_host_is_ignored(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    feed = aggregator(tmp_path)
    redirect(httpx_mock, MSRC_CVE + "CVE-2026-1", "https://elsewhere.example/cve")
    httpx_mock.add_response(url="https://elsewhere.example/cve", json={"severity": "Critical"})
    assert feed._fetch_microsoft_cve_details("CVE-2026-1") is None


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/rss",
        "http://10.0.0.5/rss",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/rss",
        "http://224.0.0.1/rss",
        "http://0.0.0.0/rss",
        "http://[::1]/rss",
        "http://[fe80::1]/rss",
        "http://[fd00::1]/rss",
        "http://[::ffff:10.0.0.1]/rss",
        "http://[64:ff9b::a00:1]/rss",
        "http://[2002:a00:1::]/rss",
        "http://internal.example/rss",
        "http://mixed.example/rss",
        "http://unknown.example/rss",
    ],
)
def test_public_feed_may_not_redirect_inside(
    tmp_path: Path, httpx_mock: HTTPXMock, names: dict[str, list[str]], target: str
) -> None:
    names.update(
        {
            "internal.example": [PRIVATE],
            "mixed.example": [PUBLIC, PRIVATE],
            "unknown.example": [],
        }
    )
    redirect(httpx_mock, SHIPPED, target)
    feed = aggregator(tmp_path, rss_feeds=[{"url": SHIPPED}])
    assert feed.fetch_rss_feeds() == []
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("addresses", [[PUBLIC, PRIVATE], []])
def test_a_source_that_may_be_public_counts_as_public(
    tmp_path: Path, httpx_mock: HTTPXMock, names: dict[str, list[str]], addresses: list[str]
) -> None:
    """Its owner controls its records, so one private address must not unlock anything."""
    names["feed.example"] = addresses
    redirect(httpx_mock, SHIPPED, "http://10.0.0.5/rss")
    assert aggregator(tmp_path, rss_feeds=[{"url": SHIPPED}]).fetch_rss_feeds() == []
    assert len(httpx_mock.get_requests()) == 1


def test_a_second_hop_may_not_go_inside_either(tmp_path: Path, httpx_mock: HTTPXMock) -> None:
    redirect(httpx_mock, SHIPPED, "https://hop.example/rss")
    redirect(httpx_mock, "https://hop.example/rss", "http://10.0.0.5/rss")
    assert aggregator(tmp_path, rss_feeds=[{"url": SHIPPED}]).fetch_rss_feeds() == []
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("target", ["http://10.0.0.6/rss", "http://wiki.corp/rss", SHIPPED])
def test_a_feed_configured_inside_still_works(
    tmp_path: Path, httpx_mock: HTTPXMock, names: dict[str, list[str]], target: str
) -> None:
    names["wiki.corp"] = [PRIVATE]
    url = "http://10.0.0.5/rss"
    redirect(httpx_mock, url, target)
    httpx_mock.add_response(url=target, text=rss("Inside"))
    feed = aggregator(tmp_path, rss_feeds=[{"url": url}])
    assert [item["title"] for item in feed.fetch_rss_feeds()] == ["Inside"]


async def test_the_connected_peer_outranks_name_resolution(
    tmp_path: Path, names: dict[str, list[str]]
) -> None:
    """A name that now answers with a private address was still reached in public."""

    class Stream:
        def get_extra_info(self, _info: str) -> tuple[str, int]:
            return (PUBLIC, 443)

    names["rebound.example"] = [PRIVATE]
    feed = aggregator(tmp_path)
    reached = httpx.Response(302, extensions={"network_stream": Stream()})
    assert await feed._is_public("rebound.example", reached)
    assert not await feed._is_public("rebound.example", httpx.Response(302))


def test_oversized_integer_score_is_dropped_not_raised(tmp_path: Path) -> None:
    normalized = FeedAggregator._normalize_item({"title": "t", "cvss_score": 10**400})
    assert normalized is not None and normalized["cvss_score"] is None
