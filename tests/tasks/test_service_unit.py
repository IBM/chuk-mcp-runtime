"""TaskService lifecycle against an in-memory store (no Redis server required)."""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from mcp.types import CallToolResult, TextContent

from chuk_mcp_runtime.server.request_context import send_progress
from chuk_mcp_runtime.session.native_session_management import SessionNotFoundError
from chuk_mcp_runtime.tasks.context import ContextSnapshot
from chuk_mcp_runtime.tasks.errors import (
    TaskError,
    TaskExecutionError,
    TaskStoreUnavailableError,
)
from chuk_mcp_runtime.tasks.service import Execution, TaskService

from .fakes import FakeTaskStore

pytestmark = pytest.mark.asyncio


def snap(session="sess"):
    return ContextSnapshot("", None, session, ())


def text(value="ok"):
    return CallToolResult(content=[TextContent(type="text", text=value)])


async def terminal(store, task_id, owner=""):
    async with asyncio.timeout(3):
        while True:
            record = await store.get(task_id, owner)
            if record.status != "working":
                return record
            await asyncio.sleep(0.005)


async def eventually(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


def reason(record):
    return record.wire(1000).error["data"]["reason"]


@pytest.fixture
def store():
    return FakeTaskStore()


@pytest_asyncio.fixture
async def service(store, fast_config):
    engine = TaskService(store, fast_config)
    await engine.start()
    yield engine
    await engine.close()


async def test_completed_task_reports_progress_and_frees_slot(service, store):
    async def invoke():
        await send_progress(1, 2, "half")
        return text("done")

    created = await service.submit(invoke, snap(), 3, "tool")
    assert created.status == "working"
    record = await terminal(store, created.task_id)
    assert record.status == "completed"
    assert record.wire(1000).result["content"][0]["text"] == "done"
    assert record.fields["status_message"] == "half"
    await eventually(lambda: service._slots == 0 and not service._executions)


async def test_start_is_idempotent_and_close_stops_reaper(store, fast_config):
    engine = TaskService(store, fast_config)
    await engine.start()
    first = engine._maintenance
    await engine.start()
    assert engine._maintenance is first
    await eventually(lambda: store.reaped >= 2)
    await engine.close()
    assert first.done()
    assert store.closed


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
async def test_submit_requires_positive_finite_timeout(service, timeout):
    with pytest.raises(TaskError) as exc:
        await service.submit(lambda: None, snap(), timeout, "tool")
    assert exc.value.reason == "timeout"
    assert service._slots == 0


async def test_submit_rejects_when_draining_or_at_capacity(service):
    release = asyncio.Event()

    async def invoke():
        await release.wait()
        return text()

    service.config.concurrency = 1
    await service.submit(invoke, snap(), 3, "tool")
    with pytest.raises(TaskError) as exc:
        await service.submit(invoke, snap(), 3, "tool")
    assert exc.value.reason == "capacity"
    service.config.accept_new = False
    with pytest.raises(TaskError) as exc:
        await service.submit(invoke, snap(), 3, "tool")
    assert exc.value.reason == "draining"
    release.set()


async def test_create_failure_releases_slot_without_running_tool(service, store):
    store.errors["create"] = TaskStoreUnavailableError()
    ran = []

    async def invoke():
        ran.append(1)
        return text()

    with pytest.raises(TaskStoreUnavailableError):
        await service.submit(invoke, snap(), 3, "tool")
    assert service._slots == 0 and not ran
    assert store.count("finish") == 0


async def test_session_allocation_failure_fails_the_accepted_task(store, fast_config):
    class Sessions:
        async def create_session(self, user_id=None):
            raise RuntimeError("secret session backend detail")

    engine = TaskService(store, fast_config, Sessions())
    await engine.start()
    try:
        with pytest.raises(RuntimeError):
            await engine.submit(lambda: text(), snap(""), 3, "tool")
        assert engine._slots == 0
        (record,) = [store.records[key] for key in store.records]
        assert record["status"] == "failed"
        assert "secret" not in record["error"]
        assert '"reason": "context"' in record["error"]
    finally:
        await engine.close()


async def test_session_is_allocated_for_sessionless_submission(store, fast_config):
    seen = []

    class Sessions:
        async def create_session(self, user_id=None):
            return "fresh"

        async def get_session_metadata(self, session_id):
            return SimpleNamespace(expires_at=None)

    from chuk_mcp_runtime.session.native_session_management import get_session_or_none

    async def invoke():
        seen.append(get_session_or_none())
        return text()

    engine = TaskService(store, fast_config, Sessions())
    await engine.start()
    try:
        created = await engine.submit(invoke, snap(""), 3, "tool")
        await terminal(store, created.task_id)
        assert seen == ["fresh"]
    finally:
        await engine.close()


async def test_tool_exception_becomes_opaque_failure(service, store, caplog):
    async def invoke():
        raise ValueError("password=hunter2")

    created = await service.submit(invoke, snap(), 3, "tool")
    record = await terminal(store, created.task_id)
    assert reason(record) == "execution"
    assert "hunter2" not in record.fields["error"]
    assert "hunter2" not in caplog.text


async def test_task_error_from_tool_is_reported_without_logging_frames(service, store):
    async def invoke():
        raise TaskExecutionError("custom", "known failure")

    record = await terminal(store, (await service.submit(invoke, snap(), 3, "t")).task_id)
    assert reason(record) == "custom"


async def test_tool_reported_cancellation_error_is_cancelled(service, store):
    async def invoke():
        raise TaskExecutionError("cancelled", "stop")

    record = await terminal(store, (await service.submit(invoke, snap(), 3, "t")).task_id)
    assert record.status == "cancelled"


async def test_serialization_failure_is_failure_not_completion(service, store):
    async def invoke():
        return CallToolResult(content=[TextContent(type="text", text="x" * 9000)])

    service.config.max_result_bytes = 1024
    record = await terminal(store, (await service.submit(invoke, snap(), 3, "t")).task_id)
    assert reason(record) == "output_limit"


async def test_timeout_is_recorded_as_tool_error_text(service, store):
    async def invoke():
        await asyncio.sleep(30)

    record = await terminal(store, (await service.submit(invoke, snap(), 0.05, "slow")).task_id)
    assert record.status == "completed"
    assert "timed out after 0.1s" in record.wire(1000).result["content"][0]["text"]


async def test_cancel_interrupts_cooperative_tool(service, store):
    started = asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(30)

    created = await service.submit(invoke, snap(), 3, "tool")
    await started.wait()
    await service.cancel(created.task_id, "")
    assert (await terminal(store, created.task_id)).status == "cancelled"


async def test_cancel_of_finished_task_is_a_noop(service, store):
    created = await service.submit(lambda: _done(), snap(), 3, "tool")
    await terminal(store, created.task_id)
    await service.cancel(created.task_id, "")
    assert store.records[created.task_id]["status"] == "completed"


async def _done():
    return text()


async def test_cancel_before_start_never_runs_tool(store, fast_config, monkeypatch):
    ran = []

    async def invoke():
        ran.append(1)
        return text()

    engine = TaskService(store, fast_config)
    gate = asyncio.Event()
    original = store.start

    async def gated(*args):
        await gate.wait()
        return await original(*args)

    monkeypatch.setattr(store, "start", gated)
    created = await engine.submit(invoke, snap(), 3, "tool")
    await asyncio.sleep(0.01)
    store.records[created.task_id]["cancel_requested"] = "1"
    gate.set()
    record = await terminal(store, created.task_id)
    await engine.close()
    assert record.status == "cancelled" and not ran


async def test_signal_before_entry_prevents_invocation(service, store):
    execution = Execution("tok", snap(), 1e18, 1e18)
    service._signal(execution, "user_cancel")
    service._signal(execution, "lease_lost")
    assert execution.reason == "user_cancel"
    with pytest.raises(asyncio.CancelledError):
        execution.check_active()


async def test_check_active_enforces_lease_and_deadline():
    with pytest.raises(TaskExecutionError):
        Execution("t", snap(), 0, 1e18).check_active()
    with pytest.raises(TimeoutError):
        Execution("t", snap(), 1e18, 0).check_active()
    Execution("t", snap(), 1e18, 1e18).check_active()


async def test_cancel_rejected_while_closing(service):
    service.closing = True
    with pytest.raises(TaskError) as exc:
        await service.cancel("x", "")
    assert exc.value.reason == "draining"
    service.closing = False


async def test_lease_loss_discovered_by_heartbeat_interrupts_tool(service, store):
    started = asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(30)

    created = await service.submit(invoke, snap(), 3, "tool")
    await started.wait()
    store.records[created.task_id]["token"] = "someone-else"
    # The old owner's token no longer matches: it stops, and cannot write an outcome.
    await eventually(lambda: service._slots == 0)
    assert store.count("renew") == 1
    assert store.records[created.task_id]["status"] == "working"


async def test_heartbeat_sees_terminal_record_and_stops(service, store, monkeypatch):
    started = asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(30)

    async def renewed(task_id, token):
        from chuk_mcp_runtime.tasks.models import TaskRecord

        return TaskRecord({**store.records[task_id], "status": "failed"})

    monkeypatch.setattr(store, "renew", renewed)
    created = await service.submit(invoke, snap(), 3, "tool")
    await started.wait()
    await eventually(lambda: service._slots == 0)
    assert store.records[created.task_id]["status"] == "failed"
    assert reason(await store.get(created.task_id, "")) == "lease_lost"


async def test_heartbeat_applies_cancel_requested_by_another_worker(service, store):
    started = asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(30)

    created = await service.submit(invoke, snap(), 3, "tool")
    await started.wait()
    store.records[created.task_id]["cancel_requested"] = "1"
    assert (await terminal(store, created.task_id)).status == "cancelled"


async def test_heartbeat_survives_unavailable_store_then_recovers(service, store):
    started, release = asyncio.Event(), asyncio.Event()

    async def invoke():
        started.set()
        await release.wait()
        return text()

    store.errors["renew"] = TaskStoreUnavailableError()
    created = await service.submit(invoke, snap(), 3, "tool")
    await started.wait()
    await eventually(lambda: store.count("renew") >= 2)
    del store.errors["renew"]
    release.set()
    assert (await terminal(store, created.task_id)).status == "completed"


async def test_heartbeat_task_error_means_lease_lost(service, store):
    async def invoke():
        await asyncio.sleep(30)

    store.errors["renew"] = TaskExecutionError("lease_lost", "gone")
    created = await service.submit(invoke, snap(), 3, "tool")
    await eventually(lambda: service._slots == 0)
    assert store.count("renew") == 1
    assert created.task_id in store.records


class HeartbeatSessions:
    def __init__(self, *, expires_in=None, extend=True, error=None):
        self.expires_in = expires_in
        self.extend = extend
        self.error = error
        self.extended = 0

    async def get_session_metadata(self, session_id):
        if self.error:
            raise self.error
        expires = (
            (datetime.now(timezone.utc) + self.expires_in).isoformat().replace("+00:00", "Z")
            if self.expires_in is not None
            else None
        )
        return SimpleNamespace(expires_at=expires)

    async def extend_session(self, session_id):
        self.extended += 1
        return self.extend


async def run_with_sessions(store, config, sessions, *, expect="completed"):
    started, release = asyncio.Event(), asyncio.Event()

    async def invoke():
        started.set()
        await release.wait()
        return text()

    engine = TaskService(store, config, sessions)
    await engine.start()
    try:
        created = await engine.submit(invoke, snap("sess"), 3, "tool")
        await started.wait()
        # Either the heartbeat keeps running, or it ends the task on its own.
        await eventually(
            lambda: (
                store.count("renew") >= 3 or store.records[created.task_id]["status"] != "working"
            )
        )
        release.set()
        return await terminal(store, created.task_id)
    finally:
        release.set()
        await engine.close()


async def test_heartbeat_extends_sessions_close_to_expiry(store, fast_config):
    sessions = HeartbeatSessions(expires_in=timedelta(seconds=0.2))
    record = await run_with_sessions(store, fast_config, sessions)
    assert sessions.extended >= 1
    assert record.status == "completed"


async def test_heartbeat_leaves_distant_sessions_alone(store, fast_config):
    sessions = HeartbeatSessions(expires_in=timedelta(hours=5))
    await run_with_sessions(store, fast_config, sessions)
    assert sessions.extended == 0


async def test_session_that_cannot_be_extended_fails_the_task(store, fast_config):
    sessions = HeartbeatSessions(expires_in=timedelta(seconds=0.1), extend=False)
    record = await run_with_sessions(store, fast_config, sessions)
    assert reason(record) == "session_expired"


@pytest.mark.parametrize("error", [SessionNotFoundError("gone"), RuntimeError("boom")])
async def test_session_lookup_errors_fail_the_task(store, fast_config, error):
    record = await run_with_sessions(store, fast_config, HeartbeatSessions(error=error))
    assert reason(record) == "session_expired"


async def test_watchdog_fails_task_when_lease_cannot_be_renewed(service, store):
    async def hung(*args):
        await asyncio.sleep(30)

    store.renew = hung
    created = await service.submit(lambda: asyncio.sleep(30), snap(), 3, "tool")
    assert reason(await terminal(store, created.task_id)) == "lease_lost"


async def test_start_rejection_ends_without_running_tool(service, store):
    ran = []

    async def invoke():
        ran.append(1)
        return text()

    store.errors["start"] = TaskExecutionError("already_started", "no")
    created = await service.submit(invoke, snap(), 3, "tool")
    await eventually(lambda: service._slots == 0)
    assert not ran
    assert reason(await store.get(created.task_id, "")) == "already_started"


async def test_non_working_record_at_start_skips_execution(service, store, monkeypatch):
    ran = []
    from chuk_mcp_runtime.tasks.models import TaskRecord

    async def already_done(task_id, token):
        return TaskRecord({**store.records[task_id], "status": "failed"})

    async def invoke():
        ran.append(1)
        return text()

    monkeypatch.setattr(store, "start", already_done)
    await service.submit(invoke, snap(), 3, "tool")
    await eventually(lambda: service._slots == 0)
    assert not ran


async def test_unrecordable_outcome_is_swallowed(service, store, caplog):
    store.errors["finish"] = TaskStoreUnavailableError()
    created = await service.submit(lambda: _done(), snap(), 3, "tool")
    await eventually(lambda: store.count("finish") >= 1 and service._slots == 0)
    assert store.records[created.task_id]["status"] == "working"
    assert "could not be recorded" in caplog.text


async def test_reaper_warns_once_while_storage_is_down(store, fast_config, caplog):
    store.errors["reap"] = TaskStoreUnavailableError()
    engine = TaskService(store, fast_config)
    await engine.start()
    await eventually(lambda: store.count("reap") >= 4)
    await engine.close()
    assert caplog.text.count("Task storage unavailable") == 1


async def test_close_interrupts_uncooperative_wait_and_rejects_new_work(service, store):
    started = asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(30)

    created = await service.submit(invoke, snap(), 3, "tool")
    await started.wait()
    await service.close()
    assert reason(await store.get(created.task_id, "")) == "worker_shutdown"
    with pytest.raises(TaskError):
        await service.submit(invoke, snap(), 3, "tool")


async def test_requester_cancellation_does_not_abort_admission(service, store, monkeypatch):
    gate = asyncio.Event()
    original = store.create

    async def slow(*args):
        await gate.wait()
        return await original(*args)

    monkeypatch.setattr(store, "create", slow)
    requester = asyncio.create_task(service.submit(lambda: _done(), snap(), 3, "tool"))
    await asyncio.sleep(0.01)
    requester.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await requester
    gate.set()
    await eventually(lambda: store.records and service._slots == 0)
    (task_id,) = store.records
    assert (await terminal(store, task_id)).status == "completed"
