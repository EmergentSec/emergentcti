"""Feed parsing child process, run only by ``feed_sandbox`` as ``python -I -B <this file>``.

Reads one UTF-8 feed document from stdin and writes JSON lines to stdout: one
object per entry, then ``{"end": <number of entries>}``. Only the fields the
aggregator uses are written, and whole: a cut-off text could lose a TLP marking.

It imports only the standard library and feedparser (never ``cti``), so it loads
no settings or secrets. Before reading any input it limits itself (see
:func:`restrict`). The limits are backstops; the parent kills it at its deadline.
"""

from __future__ import annotations

import io
import json
import signal
import sys
from contextlib import suppress

MEMORY_BYTES = 192 * 1024 * 1024
CPU_SECONDS = 20
#: Ends this process even when the parent is gone.
ALARM_SECONDS = 25

FIELDS = ("title", "link", "summary", "published", "updated", "id")
TAG_FIELDS = ("term", "scheme", "label")

_BLOCKED_EVENT_PREFIXES = (
    "socket.",
    "subprocess.",
    "os.system",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
    "os.fork",
    "os.kill",
    "pty.",
    "urllib.",
    "http.",
    "ftplib.",
    "ctypes.",
    "webbrowser.",
)
_WRITE_FLAGS = 0o1 | 0o2 | 0o100 | 0o1000 | 0o2000  # O_WRONLY O_RDWR O_CREAT O_TRUNC O_APPEND


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event.startswith(_BLOCKED_EVENT_PREFIXES):
        raise PermissionError(f"blocked in feed sandbox: {event}")
    if event == "open" and len(args) >= 3:
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(char in mode for char in "wax+")) or (
            isinstance(flags, int) and flags & _WRITE_FLAGS
        ):
            raise PermissionError("blocked in feed sandbox: write open")


def _die_with_parent() -> None:
    import ctypes

    ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG


def restrict() -> None:
    """Give up what parsing does not need. Linux enforces all of it, others what they can."""
    linux = sys.platform == "linux"
    # A signal mask or an ignored signal would be inherited from the parent.
    signal.pthread_sigmask(signal.SIG_SETMASK, ())
    for name in ("SIGALRM", "SIGXCPU"):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
    signal.setitimer(signal.ITIMER_REAL, ALARM_SECONDS)
    if linux:
        _die_with_parent()
        # If the container runs out of memory, this goes before the API does.
        with suppress(OSError), open("/proc/self/oom_score_adj", "w") as file:
            file.write("1000")

    import resource

    for limit, value in (
        ("RLIMIT_CORE", 0),
        ("RLIMIT_FSIZE", 0),
        ("RLIMIT_NPROC", 0),
        ("RLIMIT_CPU", CPU_SECONDS),
        ("RLIMIT_AS", MEMORY_BYTES),
    ):
        kind = getattr(resource, limit)
        _, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        try:
            resource.setrlimit(kind, (value, value))
        except (OSError, ValueError):  # macOS does not support every limit.
            if linux:
                raise
    sys.addaudithook(_audit)


def main() -> int:
    restrict()
    import feedparser

    # feedparser treats bytes as a path to open; a stream it only reads.
    feed = feedparser.parse(
        io.BytesIO(sys.stdin.buffer.read()),
        response_headers={"content-type": "application/xml; charset=utf-8"},
    )
    out = sys.stdout.buffer

    def emit(value: dict[str, object]) -> None:
        line = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        out.write(line.encode("utf-8", "replace") + b"\n")

    for entry in feed.entries:
        # By get(): feedparser's own fallbacks, such as "updated" from "published".
        fields: dict[str, object] = {
            name: value for name in FIELDS if isinstance(value := entry.get(name), str)
        }
        tags = [
            {name: value for name in TAG_FIELDS if isinstance(value := tag.get(name), str)}
            for tag in entry.get("tags") or ()
        ]
        if tags:
            fields["tags"] = tags
        emit(fields)
    emit({"end": len(feed.entries)})
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
