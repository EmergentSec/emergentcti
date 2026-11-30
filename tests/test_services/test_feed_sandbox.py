"""The feed parsing child process: limits, isolation and cleanup. Linux only, like the image."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import feedparser
import pytest

from cti.services.threat_intel import feed_sandbox, pipeline
from cti.services.threat_intel.feed_aggregator import (
    FeedAggregationCancelledError,
    FeedAggregator,
)

if TYPE_CHECKING:
    from pytest_httpx import HTTPXMock

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="uses /proc and rlimits")

MSRC_RSS = "https://api.msrc.microsoft.com/update-guide/rss"
CISCO_RSS = "https://sec.cloudapps.cisco.com/security/center/events.x?mode=rssfeed"
SLOW_URL = "https://example.test/slow"
GOOD_URL = "https://example.test/good"
GOOD = "<rss><channel><item><title>Good</title><link>https://e.test/1</link></item></channel></rss>"


def _rss(item: bytes) -> bytes:
    return b"<rss><channel><item><title>x</title>" + item + b"</item></channel></rss>"


def _described(text: bytes) -> bytes:
    return _rss(b"<description>" + text + b"</description>")


#: Each takes far longer than the deadlines used here, uninterrupted.
SLOW = {
    "style": _described(b'&lt;p style="' + b" " * 400_000 + b'"&gt;'),
    "comments": _described(b"&lt;!--" * 300_000),
    "author": _rss(b"<author>" + b"a" * 400_000 + b"</author>"),
    "author-dots": _rss(b"<author>" + b"a." * 200_000 + b"@</author>"),
    "attributes": b"<rss><channel><item><title "
    + b" ".join(b'a%d="1"' % n for n in range(120_000))
    + b">x</title></item></channel></rss>",
    "namespaces": b"<rss><channel>"
    + b"".join(b'<x%d:a xmlns:x%d="u%d"/>' % (n, n, n) for n in range(80_000))
    + b"</channel></rss>",
    "categories": _rss(b"".join(b"<category>%d</category>" % n for n in range(120_000))),
}


def aggregator(tmp_path: Path, **config: object) -> FeedAggregator:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"state_file": str(tmp_path / "state.json"), **config}))
    return FeedAggregator(str(path))


def children() -> set[int]:
    """Direct children of this process, zombies included."""
    found = set()
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            fields = stat.read_text().rpartition(")")[2].split()
            if int(fields[1]) == os.getpid():
                found.add(int(stat.parent.name))
    return found


@pytest.fixture(autouse=True)
def nothing_left_behind() -> object:
    before = children(), threading.active_count(), len(os.listdir("/proc/self/fd"))
    yield
    deadline = time.monotonic() + 2
    while threading.active_count() > before[1] and time.monotonic() < deadline:
        time.sleep(0.01)
    after = children(), threading.active_count(), len(os.listdir("/proc/self/fd"))
    assert after[0] <= before[0], "a child is still running or was not reaped"
    assert after[1] <= before[1], "a thread leaked"
    assert after[2] <= before[2], "a descriptor leaked"


def child_runs(monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    argv = [sys.executable, "-I", "-c", textwrap.dedent(script)]
    monkeypatch.setattr(feed_sandbox, "_worker_argv", lambda: argv)


def wait_until(condition: object) -> None:
    deadline = time.monotonic() + 10
    while not condition():  # type: ignore[operator]
        assert time.monotonic() < deadline
        time.sleep(0.01)


# ── Slow input, through the real entry points ──────────────────────────────


@pytest.mark.parametrize("name", SLOW)
async def test_slow_feed_ends_at_the_deadline_and_only_it_fails(
    name: str,
    tmp_path: Path,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(feed_sandbox, "DEADLINE_SECONDS", 3.0)
    feeds = [{"name": "slow", "url": SLOW_URL}, {"name": "good", "url": GOOD_URL}]
    feed = aggregator(tmp_path, rss_feeds=feeds)
    httpx_mock.add_response(url=SLOW_URL, content=SLOW[name])
    httpx_mock.add_response(url=GOOD_URL, text=GOOD)

    worst = 0.0
    started = time.monotonic()
    task = asyncio.create_task(asyncio.to_thread(feed.aggregate))
    while not task.done():
        tick = time.monotonic()
        await asyncio.sleep(0.01)
        worst = max(worst, time.monotonic() - tick)
    report = await task
    elapsed = time.monotonic() - started
    await asyncio.get_running_loop().shutdown_default_executor()

    assert [item["title"] for item in report["items"]] == ["Good"]
    assert 2.5 < elapsed < 9
    assert worst < 1.5, "the event loop was held up"
    assert len(json.loads((tmp_path / "state.json").read_text())["seen_items"]) == 1
    assert "Error fetching slow: FeedParseTimeoutError" in caplog.text


@pytest.mark.parametrize(
    ("config", "url"),
    [
        ({"rss_feeds": [{"url": GOOD_URL}]}, GOOD_URL),
        ({"vendors": [{"name": "Microsoft"}]}, MSRC_RSS),
        ({"vendors": [{"name": "Cisco"}]}, CISCO_RSS),
    ],
    ids=["rss", "microsoft", "cisco"],
)
def test_every_feed_is_parsed_in_the_child(
    config: dict[str, object],
    url: str,
    tmp_path: Path,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("parsed in the API process")

    monkeypatch.setattr(feedparser, "parse", refuse)
    httpx_mock.add_response(url=url, text=GOOD)
    report = aggregator(tmp_path, **config).aggregate()
    assert [item["title"] for item in report["items"]] == ["Good"]


def test_pipeline_entry_point_survives_a_crashing_feed(
    tmp_path: Path, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit that kills this one is the child's own, not a stub."""
    monkeypatch.setattr(feed_sandbox, "DEADLINE_SECONDS", 3.0)
    feeds = [{"name": "slow", "url": SLOW_URL}, {"name": "good", "url": GOOD_URL}]
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"rss_feeds": feeds}))
    httpx_mock.add_response(url=SLOW_URL, content=SLOW["style"])
    httpx_mock.add_response(url=GOOD_URL, text=GOOD)
    result = pipeline.fetch_feeds(config_path=str(config), data_dir=str(tmp_path / "data"))
    assert [item["title"] for item in result.items] == ["Good"]


# ── Normal feeds ───────────────────────────────────────────────────────────


def test_fields_match_what_feedparser_gives() -> None:
    document = b"""<?xml version='1.0' encoding='utf-8'?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>T &lt;b&gt; \xe2\x82\xac</title><id>urn:1</id><link href="https://e.test/1"/>
<summary>S</summary><published>2026-01-02T00:00:00Z</published>
<updated>2026-01-03T00:00:00Z</updated>
<category term="RED" scheme="TLP" label="TLP:RED"/><category term="plain"/></entry>
<entry><title>only published</title><published>2026-01-02T00:00:00Z</published></entry>
<entry><updated>2026-01-03T00:00:00Z</updated></entry>
<entry/>
</feed>"""
    expected = feedparser.parse(
        document, response_headers={"content-type": "application/xml; charset=utf-8"}
    )
    feed = feed_sandbox.parse(document)
    assert len(feed.entries) == len(expected.entries) == 4
    for entry, want in zip(feed.entries, expected.entries, strict=True):
        for field in ("title", "link", "summary", "published", "id"):
            assert entry.get(field, "") == want.get(field, "")
        fallback = want.get("updated", "")
        assert entry.get("published", entry.get("updated", "")) == want.get("published", fallback)
    # Categories can carry a TLP marking.
    assert feed.entries[0]["tags"] == [
        {"term": "RED", "scheme": "TLP", "label": "TLP:RED"},
        {"term": "plain"},
    ]


def test_text_is_never_cut_short() -> None:
    text = "x" * 1_000_000 + " TLP:RED"
    (entry,) = feed_sandbox.parse(_described(text.encode())).entries
    assert entry["summary"] == text


@pytest.mark.parametrize("ending", [b"</channel></rss>", b"</channel></rss"], ids=["xml", "loose"])
def test_large_normal_feed_works(ending: bytes) -> None:
    item = (
        b"<item><title>Advisory %d</title><link>https://e.test/%d</link><guid>g%d</guid>"
        b"<pubDate>Mon, 02 Jan 2026 10:00:00 GMT</pubDate><description>"
        + b"lorem ipsum " * 150
        + "€".encode()
        + b"</description></item>"
    )
    body = b"".join(item % (n, n, n) for n in range(8 * 1024 * 1024 // len(item)))
    feed = feed_sandbox.parse(
        b"<?xml version='1.0' encoding='utf-8'?>\n<rss><channel>" + body + ending
    )
    assert len(feed.entries) > 3_500
    assert feed.entries[-1]["title"] == f"Advisory {len(feed.entries) - 1}"


@pytest.mark.parametrize("document", [b"", b"not xml", b"<rss><channel></channel></rss>"])
def test_document_without_entries_is_not_an_error(document: bytes) -> None:
    assert feed_sandbox.parse(document).entries == []


@pytest.mark.parametrize(
    "document",
    [
        b"<rss><channel>" + b"<item><title>1</title></item>" * 30 + b"</channel></rss>",
        _rss(b"".join(b"<category>%d</category>" % n for n in range(30))),
    ],
    ids=["entries", "tags"],
)
def test_too_many_entries_or_tags_fail_the_feed(
    document: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feed_sandbox, "MAX_ENTRIES", 29)
    monkeypatch.setattr(feed_sandbox, "MAX_TAGS", 29)
    with pytest.raises(feed_sandbox.FeedParseOutputError):
        feed_sandbox.parse(document)
    monkeypatch.setattr(feed_sandbox, "MAX_ENTRIES", 30)
    monkeypatch.setattr(feed_sandbox, "MAX_TAGS", 30)
    assert feed_sandbox.parse(document).entries


# ── Isolation ──────────────────────────────────────────────────────────────

INSPECT = """
    import json, os, sys
    sys.stdin.buffer.read()
    seen = {"env": dict(os.environ), "cwd": os.getcwd(), "argv": sys.orig_argv[:2],
            "fds": [n for n in os.listdir("/proc/self/fd") if os.path.exists(f"/proc/self/fd/{n}")],
            "flags": [sys.flags.isolated, sys.flags.safe_path]}
    print(json.dumps({"title": json.dumps(seen)}))
    print('{"end": 1}')
"""


def test_child_inherits_no_environment_descriptors_or_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("NVD_API_KEY", "JWT_SECRET_KEY", "FEED_ENCRYPTION_KEY", "PYTHONPATH", "PATH"):
        monkeypatch.setenv(name, "s3cret")
    monkeypatch.chdir(tmp_path)
    child_runs(monkeypatch, INSPECT)
    with open(tmp_path / "secret", "w") as file:
        os.set_inheritable(file.fileno(), True)
        (entry,) = feed_sandbox.parse(b"x").entries
    seen = json.loads(entry["title"])
    assert seen["env"] == {"LC_ALL": "C.UTF-8"}
    assert seen["cwd"] == "/"
    assert sorted(seen["fds"]) == ["0", "1", "2"]
    assert seen["flags"] == [1, True]


def test_real_command_is_fixed_and_its_environment_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The actual worker, observed from outside while it is stuck in a regex."""
    monkeypatch.setenv("NVD_API_KEY", "s3cret")
    (tmp_path / "feedparser.py").write_text("raise SystemExit(0)")  # Must not be imported.
    monkeypatch.chdir(tmp_path)
    before = children()
    cancelled = threading.Event()
    errors: list[BaseException] = []

    def parse() -> None:
        try:
            feed_sandbox.parse(SLOW["style"], cancelled)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=parse)
    thread.start()
    try:
        wait_until(lambda: children() - before)
        (pid,) = children() - before
        proc = Path(f"/proc/{pid}")
        wait_until(lambda: b"-I" in (proc / "cmdline").read_bytes())
        argv = (proc / "cmdline").read_bytes().split(b"\0")[:-1]
        worker = os.fsencode(feed_sandbox.WORKER_PATH)
        assert argv == [os.fsencode(sys.executable), b"-I", b"-B", worker]
        assert (proc / "environ").read_bytes() == b"LC_ALL=C.UTF-8\0"

        def limits() -> dict[str, str]:
            rows = (proc / "limits").read_text().splitlines()[1:]
            return {row[:26].strip(): row[26:].split()[0] for row in rows}

        # The last one to be set.
        wait_until(lambda: limits()["Max address space"] == str(192 * 1024 * 1024))
        assert limits()["Max cpu time"] == "20"
        assert limits()["Max processes"] == "0"
        assert limits()["Max core file size"] == limits()["Max file size"] == "0"
        assert (proc / "oom_score_adj").read_text().strip() == "1000"
    finally:
        cancelled.set()
        thread.join()
    assert [type(exc).__name__ for exc in errors] == ["FeedParseCancelledError"]


@pytest.mark.parametrize(
    "attack",
    [
        "import socket; socket.create_connection(('127.0.0.1', 9), 1)",
        "import subprocess; subprocess.run(['/bin/true'])",
        "import os; os.fork()",
        "open('/tmp/feed-sandbox-escape', 'w')",
    ],
)
def test_worker_refuses_network_processes_and_writes(attack: str) -> None:
    code = (
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('w', {str(feed_sandbox.WORKER_PATH)!r})\n"
        "w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)\n"
        f"w.restrict()\ntry:\n    {attack}\nexcept PermissionError as exc:\n    print(exc)\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert out.stdout.startswith("blocked in feed sandbox"), out


def test_memory_hungry_child_is_stopped_by_its_own_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    child_runs(
        monkeypatch,
        f"""
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location("w", {str(feed_sandbox.WORKER_PATH)!r})
        w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
        w.restrict()
        hog = bytearray(400 * 1024 * 1024)
        print('{{"end": 0}}')
        """,
    )
    with pytest.raises(feed_sandbox.FeedParseCrashError):
        feed_sandbox.parse(b"x")


def test_worker_needs_no_writable_directory() -> None:
    """Covered more fully by running this file in a read-only, non-root container."""
    assert feed_sandbox.WORKER_PATH.parent == Path(feed_sandbox.__file__).parent
    assert feed_sandbox.parse(GOOD.encode()).entries[0]["title"] == "Good"


# ── Failure and cleanup ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("script", "error"),
    [
        ("import os, signal; os.kill(os.getpid(), signal.SIGSEGV)", "FeedParseCrashError"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGXCPU)", "FeedParseTimeoutError"),
        ("""print('{"end": 0}', flush=True); raise SystemExit(3)""", "FeedParseCrashError"),
        ("pass", "FeedParseOutputError"),
        ("print('{')", "FeedParseOutputError"),
        ("print('[]'); print('{\"end\": 1}')", "FeedParseOutputError"),
        ("print('[' * 100000); print('{\"end\": 1}')", "FeedParseOutputError"),
        ("print('{\"title\": \"cut off\"}')", "FeedParseOutputError"),
        ("print('{}'); print('{\"end\": 2}')", "FeedParseOutputError"),
        ("print('{\"end\": 0}'); print('{}')", "FeedParseOutputError"),
        ("print('{\"end\": 0}', end='')", "FeedParseOutputError"),
        ("print('{}'); print('{\"end\": true}')", "FeedParseOutputError"),
        (r"import sys; sys.stdout.buffer.write(b'{\"title\":\"\xff\"}\n{\"end\":1}\n')",
         "FeedParseOutputError"),
        ("print('9' * 5000); print('{\"end\": 1}')", "FeedParseOutputError"),
    ],
)  # fmt: skip
def test_bad_child_fails_only_its_feed(
    script: str,
    error: str,
    tmp_path: Path,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    key = "nvd-secret-test-98765"
    child_runs(monkeypatch, script)
    feeds = [{"name": f"bad {key}", "url": SLOW_URL}, {"url": GOOD_URL}]
    feed = aggregator(tmp_path, rss_feeds=feeds, nvd={"api_key": key, "enabled": False})
    httpx_mock.add_response(url=SLOW_URL, text=GOOD)
    httpx_mock.add_response(url=GOOD_URL, text=GOOD)
    real, calls = feed_sandbox.parse, []

    def parse(*args: object) -> object:
        calls.append(args)
        if len(calls) == 2:  # The second feed gets the real child.
            monkeypatch.setattr(feed_sandbox, "_worker_argv", argv)
        return real(*args)  # type: ignore[arg-type]

    argv = REAL_ARGV
    monkeypatch.setattr(feed_sandbox, "parse", parse)
    report = feed.aggregate()
    assert [item["title"] for item in report["items"]] == ["Good"]
    assert f"Error fetching bad [REDACTED]: {error}" in caplog.text
    assert key not in caplog.text
    assert len(feed.state["seen_items"]) == 1


REAL_ARGV = feed_sandbox._worker_argv


def test_untrusted_values_are_dropped_by_type(monkeypatch: pytest.MonkeyPatch) -> None:
    child_runs(
        monkeypatch,
        """
        import json
        print(json.dumps({"title": 1, "link": ["x"], "summary": None, "id": "ok", "raw": "no",
              "entries": {}, "tags": [1, {"term": 2, "label": "L", "x": "no"}, "s"]}))
        print(json.dumps({"tags": {"a": 1}}))
        print('{"end": 2}')
        """,
    )
    assert feed_sandbox.parse(b"x").entries == [{"id": "ok", "tags": [{"label": "L"}]}, {}]


@pytest.mark.parametrize(
    "script",
    [
        "import os\nwhile True: os.write(1, b'x' * 65536)",
        "import os\nos.write(1, b'{\"title\":\"' + b'x' * 3_000_000 + b'\"}\\n{\"end\": 1}\\n')",
    ],
    ids=["endless", "long-line"],
)
def test_oversized_output_is_cut_off(script: str, monkeypatch: pytest.MonkeyPatch) -> None:
    child_runs(monkeypatch, script)
    started = time.monotonic()
    with pytest.raises(feed_sandbox.FeedParseOutputError):
        feed_sandbox.parse(b"x")
    assert time.monotonic() - started < 10


def test_large_input_and_output_at_once_do_not_deadlock(monkeypatch: pytest.MonkeyPatch) -> None:
    child_runs(
        monkeypatch,
        """
        import os, sys
        line = b'{"title":"' + b"x" * 1_000_000 + b'"}\\n'
        for _ in range(8): sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        size = len(sys.stdin.buffer.read())
        print('{"title":"%d"}' % size)
        print('{"end": 9}')
        """,
    )
    entries = feed_sandbox.parse(b"y" * 8_000_000).entries
    assert len(entries) == 9
    assert entries[-1] == {"title": "8000000"}


@pytest.mark.parametrize(
    "script",
    [
        "import time; time.sleep(60)",
        "import os, time; os.close(1); time.sleep(60)",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        "import os\nwhile True: os.write(1, b'\\n') and __import__('time').sleep(0.05)",
    ],
    ids=["never-reads", "closes-stdout", "ignores-term", "drips"],
)
def test_hung_child_is_killed_and_reaped(script: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_sandbox, "DEADLINE_SECONDS", 0.7)
    child_runs(monkeypatch, script)
    started = time.monotonic()
    with pytest.raises(feed_sandbox.FeedParseTimeoutError):
        feed_sandbox.parse(b"y" * 8_000_000)
    assert time.monotonic() - started < 5
    # Reaping is checked by the autouse fixture.


def test_child_that_reads_part_then_writes_does_not_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The input pipe then has room, but not for a whole chunk."""
    monkeypatch.setattr(feed_sandbox, "DEADLINE_SECONDS", 5.0)
    child_runs(
        monkeypatch,
        """
        import os, sys, time
        time.sleep(0.5)
        os.read(0, 8192)
        time.sleep(0.5)
        for _ in range(8): print('{"title":"' + "x" * 1_000_000 + '"}')
        print('{"end": 8}', flush=True)
        while os.read(0, 65536): pass
        """,
    )
    # On a thread: a blocked write cannot be interrupted by the deadline.
    entries: list[object] = []
    document = b"y" * 8_000_000
    thread = threading.Thread(
        target=lambda: entries.extend(feed_sandbox.parse(document).entries), daemon=True
    )
    thread.start()
    thread.join(10)
    assert len(entries) == 8


def test_child_that_stops_reading_may_still_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    script = "import os, time; os.close(0); time.sleep(0.5); print('{\"end\": 0}')"
    child_runs(monkeypatch, script)
    assert feed_sandbox.parse(b"y" * 8_000_000).entries == []


def test_child_that_exits_without_reading_is_handled(monkeypatch: pytest.MonkeyPatch) -> None:
    child_runs(monkeypatch, "print('{\"end\": 0}')")
    assert feed_sandbox.parse(b"y" * 8_000_000).entries == []


@pytest.mark.parametrize("save_state", [True, False])
def test_cancelled_run_raises_and_saves_nothing(
    save_state: bool, tmp_path: Path, httpx_mock: HTTPXMock
) -> None:
    feeds = [{"url": SLOW_URL}, {"url": GOOD_URL}]
    feed = aggregator(tmp_path, rss_feeds=feeds, nvd={"enabled": True})
    httpx_mock.add_response(url=SLOW_URL, content=SLOW["style"])
    before = children()
    errors: list[BaseException] = []

    def run() -> None:
        try:
            feed.aggregate(save_state=save_state)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    wait_until(lambda: children() - before)
    started = time.monotonic()
    feed.cancel()
    thread.join(10)
    assert time.monotonic() - started < 3
    assert [type(exc) for exc in errors] == [FeedAggregationCancelledError]
    with pytest.raises(FeedAggregationCancelledError):
        feed.commit_state()
    assert not (tmp_path / "state.json").exists()
    assert len(httpx_mock.get_requests()) == 1  # Neither the next feed nor NVD.


def test_cancel_during_the_last_source_saves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = aggregator(tmp_path)

    def last_source() -> list[dict[str, object]]:
        feed.cancel()
        return [{"title": "x"}]

    monkeypatch.setattr(feed, "fetch_vendor_advisories", last_source)
    with pytest.raises(FeedAggregationCancelledError):
        feed.aggregate()
    assert not (tmp_path / "state.json").exists()


def test_exception_in_the_waiting_thread_kills_the_child() -> None:
    """Ctrl-C, or a timeout signal, while the main thread waits."""

    def interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, 1)
    try:
        with pytest.raises(KeyboardInterrupt):
            feed_sandbox.parse(SLOW["style"])
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_waiting_for_the_one_slot_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_sandbox, "DEADLINE_SECONDS", 0.2)
    with feed_sandbox._slot, pytest.raises(feed_sandbox.FeedParseTimeoutError):
        feed_sandbox.parse(b"x")


@pytest.mark.parametrize("ending", ["exit", "SIGKILL", "SIGTERM"])
def test_no_orphan_when_the_process_ends(ending: str) -> None:
    code = """
        import sys, threading, time, os
        from cti.services.threat_intel import feed_sandbox
        document = (b'<rss><channel><item><description>&lt;p style="' + b" " * 400_000
                    + b'"&gt;</description></item></channel></rss>')
        threading.Thread(target=feed_sandbox.parse, args=(document,), daemon=True).start()
        me = os.getpid()
        while True:
            kids = [p for p in os.listdir("/proc") if p.isdigit() and p != str(me)
                    and os.path.exists(f"/proc/{p}/stat")
                    and open(f"/proc/{p}/stat").read().rpartition(")")[2].split()[1] == str(me)]
            if kids and b"_feed_parse_worker" in open(f"/proc/{kids[0]}/cmdline", "rb").read():
                break
            time.sleep(0.05)
        time.sleep(1.5)
        print(kids[0], flush=True)
        sys.stdin.readline()  # Until the test has looked at the child: exiting kills it.
    """
    parent = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(code)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert parent.stdin is not None and parent.stdout is not None
        pid = int(parent.stdout.readline())
        assert b"_feed_parse_worker" in Path(f"/proc/{pid}/cmdline").read_bytes()
        if ending == "exit":
            parent.stdin.write("\n")
            parent.stdin.flush()
        else:
            parent.send_signal(getattr(signal, ending))
        parent.wait(10)
    finally:
        parent.kill()
        parent.wait()
        parent.stdin.close()
        parent.stdout.close()

    def gone() -> bool:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return True
        return stat.rpartition(")")[2].split()[0] == "Z"  # Reaping it is init's job.

    wait_until(gone)
    if os.getpid() == 1:  # In a container without an init, that job is ours.
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, 0)


@pytest.mark.parametrize(
    "inherited",
    [
        "pass",
        "signal.signal(signal.SIGALRM, signal.SIG_IGN)",
        "signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM])",
    ],
    ids=["default", "ignored", "blocked"],
)
def test_worker_kills_itself_if_nobody_else_does(inherited: str) -> None:
    """The kernel's alarm, which a regex holding the interpreter cannot delay."""
    code = (
        f"import importlib.util, re, signal\n{inherited}\n"
        f"spec = importlib.util.spec_from_file_location('w', {str(feed_sandbox.WORKER_PATH)!r})\n"
        "w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)\n"
        "w.ALARM_SECONDS = 1\nw.restrict()\nre.match('(a+)+$', 'a' * 60 + 'b')\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], timeout=15)
    assert out.returncode == -signal.SIGALRM


def test_start_failure_fails_the_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_sandbox, "_worker_argv", lambda: ["/nonexistent/python"])
    with pytest.raises(FileNotFoundError):
        feed_sandbox.parse(b"x")
    monkeypatch.setattr(feed_sandbox, "_worker_argv", REAL_ARGV)
    assert feed_sandbox.parse(GOOD.encode()).entries  # The slot was given back.


def test_logging_is_quiet_on_success(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    feed_sandbox.parse(GOOD.encode())
    assert caplog.records == []
