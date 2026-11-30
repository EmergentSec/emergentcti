"""Cancellation never leaves an ``initiated`` ai.request without a terminal event (#44)."""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from fastapi import HTTPException

from cti.models.ai import AiProvider
from cti.models.ai_usage import AiAction
from cti.services import audit
from cti.services.ai import gateway
from cti.services.threat_intel import pipeline
from tests.approval_helpers import mint_test_approval, mint_test_outcome

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class Log:
    """Stands in for the audit table; each write can be held open."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str | None]] = []
        self.entered = {name: asyncio.Event() for name in ("initiated", "terminal")}
        self.release = {name: asyncio.Event() for name in ("initiated", "terminal")}
        self.hold: set[str] = set()
        self.fail_initiated = False

    async def record(self, **kwargs: Any) -> uuid.UUID:
        outcome = kwargs["outcome"].value
        name = "initiated" if outcome == "initiated" else "terminal"
        self.entered[name].set()
        if name in self.hold:
            await self.release[name].wait()
        if name == "initiated" and self.fail_initiated:
            raise audit.AuditWriteError("down")
        self.events.append((outcome, kwargs["summary"].get("error_code")))
        return uuid.uuid4()


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Log:
    stand_in = Log()
    monkeypatch.setattr(audit, "record_independent", stand_in.record)
    return stand_in


def new_request() -> audit.AiRequestAudit:
    return audit.AiRequestAudit(
        audit.system_actor("test", "test"), "threat_research", AiProvider.OPENAI, "gpt-test"
    )


async def settle() -> None:
    while pending := set(audit._pending_writes):
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 5)
        await asyncio.sleep(0)  # Lets the done callbacks run.


class Session:
    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


async def dispatch(
    monkeypatch: pytest.MonkeyPatch, run: Callable[[Callable[[], Awaitable[None]]], Awaitable[Any]]
) -> Any:
    approved = mint_test_approval()

    async def run_inference(*_args: Any, before_dispatch: Any, **_kwargs: Any) -> Any:
        await run(before_dispatch)
        return mint_test_outcome(approved, "answer")

    monkeypatch.setattr(gateway, "run_inference", run_inference)
    return await pipeline._dispatch(
        Session(),  # type: ignore[arg-type]
        new_request(),
        action=AiAction.THREAT_RESEARCH,
        auth=None,  # type: ignore[arg-type]
        approved=approved,
        db_factory=None,  # type: ignore[arg-type]
    )


async def reached(event: asyncio.Event, task: asyncio.Task[Any]) -> None:
    """Wait for ``event``; a task that ends first raises instead of hanging the test."""
    waiting = asyncio.ensure_future(event.wait())
    await asyncio.wait({waiting, task}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if task.done():
        task.result()
    assert event.is_set()


async def cancel_then_release(task: asyncio.Task[Any], times: int, release: asyncio.Event) -> None:
    for _ in range(times):
        task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await settle()


@pytest.mark.parametrize("times", [1, 2, 5])
async def test_cancel_during_the_provider_call(log: Log, monkeypatch, times: int) -> None:
    sent = asyncio.Event()

    async def provider(begin: Any) -> None:
        await begin()
        sent.set()
        await asyncio.Event().wait()

    log.hold = {"terminal"}
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    await reached(sent, task)
    await cancel_then_release(task, times, log.release["terminal"])
    assert log.events == [("initiated", None), ("failed", "internal_error")]


@pytest.mark.parametrize("times", [1, 2, 5])
async def test_cancel_while_the_terminal_event_is_written(
    log: Log, monkeypatch, times: int
) -> None:
    async def provider(begin: Any) -> None:
        await begin()

    log.hold = {"terminal"}
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    await reached(log.entered["terminal"], task)
    await cancel_then_release(task, times, log.release["terminal"])
    assert log.events == [("initiated", None), ("succeeded", None)]


@pytest.mark.parametrize("times", [1, 2, 5])
async def test_cancel_while_initiated_is_written(log: Log, monkeypatch, times: int) -> None:
    """The write goes through, so it needs its terminal event too."""

    async def provider(begin: Any) -> None:
        await begin()
        raise AssertionError("sent after cancellation")

    log.hold = {"initiated"}
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    await reached(log.entered["initiated"], task)
    await cancel_then_release(task, times, log.release["initiated"])
    assert log.events == [("initiated", None), ("failed", "internal_error")]


async def test_cancel_while_initiated_fails_to_be_written(log: Log, monkeypatch) -> None:
    async def provider(begin: Any) -> None:
        await begin()

    log.hold, log.fail_initiated = {"initiated"}, True
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    await reached(log.entered["initiated"], task)
    await cancel_then_release(task, 1, log.release["initiated"])
    assert log.events == []


async def test_anyio_cancel_scope_also_leaves_a_terminal_event(log: Log, monkeypatch) -> None:
    """How a server cancels a request: again at every await until the task ends."""

    async def provider(begin: Any) -> None:
        await begin()
        scope.cancel()
        await asyncio.Event().wait()

    with anyio.CancelScope() as scope:
        await dispatch(monkeypatch, provider)
    await settle()
    assert log.events == [("initiated", None), ("failed", "internal_error")]


async def test_audit_failure_still_raises_503(log: Log, monkeypatch) -> None:
    async def provider(begin: Any) -> None:
        await begin()

    log.fail_initiated = True
    with pytest.raises(HTTPException) as excinfo:
        await dispatch(monkeypatch, provider)
    assert excinfo.value.status_code == 503
    assert log.events == []


async def test_error_is_not_masked_by_bookkeeping(log: Log, monkeypatch) -> None:
    async def provider(begin: Any) -> None:
        await begin()
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await dispatch(monkeypatch, provider)
    assert log.events == [("initiated", None), ("failed", "internal_error")]


# ── A write that outlives its deadline ─────────────────────────────────────


@pytest.mark.parametrize("written", [True, False])
async def test_late_initiated_write_gets_its_terminal_event(
    log: Log, monkeypatch, written: bool
) -> None:
    """The gateway gives up on the write; the write may still commit afterwards."""

    async def provider(begin: Any) -> None:
        async with asyncio.timeout(0.05):
            await begin()
        raise AssertionError("sent after an unconfirmed audit write")

    log.hold, log.fail_initiated = {"initiated"}, not written
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    with pytest.raises(TimeoutError):  # promptly: the caller does not wait for the write
        await asyncio.wait_for(asyncio.shield(task), 5)
    assert task.done()
    assert log.events == []
    log.release["initiated"].set()
    await settle()
    assert log.events == ([("initiated", None), ("failed", "internal_error")] if written else [])


@pytest.mark.parametrize("times", [1, 3])
async def test_cancel_while_a_failure_event_hangs(log: Log, monkeypatch, times: int) -> None:
    async def provider(begin: Any) -> None:
        await begin()
        raise RuntimeError("boom")

    log.hold = {"terminal"}
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    await reached(log.entered["terminal"], task)
    for _ in range(times):
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="boom"):  # not masked by the bookkeeping
        await task
    log.release["terminal"].set()
    await settle()
    assert log.events == [("initiated", None), ("failed", "internal_error")]


async def test_a_failing_failure_event_does_not_mask_the_error(log: Log, monkeypatch) -> None:
    original = log.record

    async def record(**kwargs: Any) -> Any:
        if kwargs["outcome"].value != "initiated":
            raise ValueError("bad event")
        return await original(**kwargs)

    async def provider(begin: Any) -> None:
        await begin()
        raise RuntimeError("boom")

    monkeypatch.setattr(audit, "record_independent", record)
    with pytest.raises(RuntimeError, match="boom"):
        await dispatch(monkeypatch, provider)


async def test_success_waits_for_its_event(log: Log, monkeypatch) -> None:
    """Only failures stop waiting: an answer is used once its success is recorded."""
    monkeypatch.setattr(audit, "FAILURE_WRITE_WAIT_SECONDS", 0.01)

    async def provider(begin: Any) -> None:
        await begin()

    log.hold = {"terminal"}
    task = asyncio.create_task(dispatch(monkeypatch, provider))
    await reached(log.entered["terminal"], task)
    await asyncio.wait({task}, timeout=0.2)
    assert not task.done()
    log.release["terminal"].set()
    assert (await task).ok
    assert log.events == [("initiated", None), ("succeeded", None)]
