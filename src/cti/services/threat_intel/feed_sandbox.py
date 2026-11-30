"""Parse one feed document in a short-lived, killable child process.

Some feedparser and expat paths take quadratic time or worse, several of them in
one C call that holds the interpreter lock: in a thread they would freeze the
whole API. The child (``_feed_parse_worker.py``) gets no environment, files or
network, limits its own CPU and memory, and is killed at a deadline. What it
returns is untrusted: bounded here, and reduced to the expected types.
"""

from __future__ import annotations

import atexit
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock
from typing import Any

import feedparser

WORKER_PATH = Path(__file__).with_name("_feed_parse_worker.py")

DEADLINE_SECONDS = 20.0
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
#: One entry. Lines are parsed one at a time, so this also bounds what JSON made
#: of tiny values can expand to in memory.
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_TAGS = 100_000

_FIELDS = ("title", "link", "summary", "published", "updated", "id")
_TAG_FIELDS = ("term", "scheme", "label")
_POLL_SECONDS = 0.1
_CHUNK_BYTES = 64 * 1024

#: One child at a time, for the memory they need.
_slot = BoundedSemaphore(1)
_running: set[subprocess.Popen[bytes]] = set()
_running_lock = Lock()
_exiting = Event()


class FeedParseError(Exception):
    """The document could not be parsed. Only the class name is ever logged."""


class FeedParseTimeoutError(FeedParseError):
    """It took too long, or used too much CPU."""


class FeedParseCrashError(FeedParseError):
    """The child failed, for example by running out of memory."""


class FeedParseOutputError(FeedParseError):
    """The child returned too much, or something other than entries."""


class FeedParseCancelledError(FeedParseError):
    """The caller gave up, or the process is exiting."""


def _worker_argv() -> list[str]:
    # -I ignores PYTHON* variables, user site and the current directory; -B writes no bytecode.
    return [sys.executable, "-I", "-B", str(WORKER_PATH)]


def parse(document: bytes, cancelled: Event | None = None) -> Any:
    """The feed in ``document``, which must declare UTF-8, as feedparser presents it.

    Blocks for at most the deadline, after waiting at most twice that for another
    parse to end. Setting ``cancelled`` ends it early.
    """
    cancelled = cancelled or Event()
    _acquire_slot(cancelled)
    try:
        output = _run(document, cancelled)
    finally:
        _slot.release()
    return feedparser.FeedParserDict(entries=_read_entries(output))


def _check(cancelled: Event, deadline: float) -> float:
    """Seconds to wait before checking again."""
    if cancelled.is_set() or _exiting.is_set():
        raise FeedParseCancelledError
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FeedParseTimeoutError
    return min(remaining, _POLL_SECONDS)


def _acquire_slot(cancelled: Event) -> None:
    deadline = time.monotonic() + 2 * DEADLINE_SECONDS
    while not _slot.acquire(timeout=_check(cancelled, deadline)):
        pass


def _run(document: bytes, cancelled: Event) -> bytes:
    deadline = time.monotonic() + DEADLINE_SECONDS
    process = subprocess.Popen(
        _worker_argv(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        close_fds=True,
        cwd="/",
        env={"LC_ALL": "C.UTF-8"},
    )
    try:
        with _running_lock:
            _running.add(process)
        output = _exchange(process, document, cancelled, deadline)
        while True:
            with suppress(subprocess.TimeoutExpired):
                returncode = process.wait(_check(cancelled, deadline))
                break
    finally:
        # Also on KeyboardInterrupt and the like: never leave it running.
        _stop(process)
        with _running_lock:
            _running.discard(process)
    if returncode in (-signal.SIGXCPU, -signal.SIGALRM):
        raise FeedParseTimeoutError
    if returncode != 0:
        raise FeedParseCrashError
    return output


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Kill (a no-op once it was reaped), reap and close the pipes."""
    process.kill()
    for pipe in (process.stdin, process.stdout):
        if pipe is not None:
            pipe.close()
    with suppress(subprocess.TimeoutExpired):
        process.wait(5)


def _exchange(
    process: subprocess.Popen[bytes], document: bytes, cancelled: Event, deadline: float
) -> bytes:
    """Write the document and read all output, at once so that neither pipe fills up."""
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout
    unsent = memoryview(document)
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        for pipe, event in ((stdin, selectors.EVENT_WRITE), (stdout, selectors.EVENT_READ)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, event)
        while True:
            for key, _ in selector.select(_check(cancelled, deadline)):
                if key.fileobj is stdout:
                    chunk = os.read(key.fd, _CHUNK_BYTES)
                    if not chunk:
                        return bytes(output)
                    output += chunk
                    if len(output) > MAX_OUTPUT_BYTES:
                        raise FeedParseOutputError
                    continue
                try:
                    unsent = unsent[os.write(key.fd, unsent[:_CHUNK_BYTES]) :]
                except BlockingIOError:
                    continue
                except BrokenPipeError:  # It stopped reading; its exit status says why.
                    unsent = unsent[:0]
                if not unsent:
                    selector.unregister(stdin)
                    stdin.close()


def _read_entries(output: bytes) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    tags = start = 0
    while True:
        end = output.find(b"\n", start)
        if not 0 <= end - start <= MAX_LINE_BYTES:
            raise FeedParseOutputError
        try:
            value = json.loads(output[start:end].decode("utf-8"))
        except (ValueError, RecursionError):
            raise FeedParseOutputError from None
        start = end + 1
        if not isinstance(value, dict):
            raise FeedParseOutputError
        if "end" in value:
            # The last line, so that output cut short is not taken for a short feed.
            count = value["end"]
            if type(count) is not int or count != len(entries) or start != len(output):
                raise FeedParseOutputError
            return entries
        entry = _read_entry(value)
        tags += len(entry.get("tags", ()))
        if len(entries) >= MAX_ENTRIES or tags > MAX_TAGS:
            raise FeedParseOutputError
        entries.append(entry)


def _read_entry(value: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        name: value[name] for name in _FIELDS if isinstance(value.get(name), str)
    }
    tags = value.get("tags")
    if isinstance(tags, list) and tags:
        entry["tags"] = [
            {name: tag[name] for name in _TAG_FIELDS if isinstance(tag.get(name), str)}
            for tag in tags
            if isinstance(tag, dict)
        ]
    return entry


@atexit.register
def _kill_running() -> None:
    """End children whose (daemon) threads this exit abandons."""
    _exiting.set()
    with _running_lock:
        for process in _running:
            process.kill()
