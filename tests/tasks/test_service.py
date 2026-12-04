import asyncio
import contextlib
import json

import pytest
import pytest_asyncio
from mcp.types import CallToolResult, TextContent

from chuk_mcp_runtime.server.request_context import (
    get_request_context,
    get_request_headers,
    send_progress,
)
from chuk_mcp_runtime.session.native_session_management import (
    get_session_or_none,
    get_user_or_none,
)
from chuk_mcp_runtime.tasks.context import ContextSnapshot
from chuk_mcp_runtime.tasks.errors import TaskError
from chuk_mcp_runtime.tasks.service import TaskService

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def snapshot(owner="", user=None):
    return ContextSnapshot(owner, user, "session-for-task", (("x-context", "secret-in-memory"),))


async def terminal(store, task_id, owner=""):
    async with asyncio.timeout(4):
        while True:
            record = await store.get(task_id, owner)
            if record.status != "working":
                return record
            await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def service(store, tasks_config):
    engine = TaskService(store, tasks_config)
    await engine.start()
    try:
        yield engine
    finally:
        await engine.close()


async def test_background_context_progress_and_complete_result(service, store):
    async def invoke():
        assert get_session_or_none() == "session-for-task"
        assert get_user_or_none() == "alice"
        assert get_request_headers()["x-context"] == "secret-in-memory"
        await send_progress(1, 2, "half done")
        return CallToolResult(
            content=[TextContent(type="text", text="done")],
            structured_content={"answer": 42},
            is_error=True,
            meta={"app/example": "metadata"},
        )

    created = await service.submit(invoke, snapshot("principal", "alice"), 3, "tool")
    result = await terminal(store, created.task_id, "principal")
    data = result.wire(1000).result
    assert result.status == "completed"
    assert data["structuredContent"] == {"answer": 42}
    assert data["isError"] is True
    assert data["_meta"]["app/example"] == "metadata"
    assert result.fields["status_message"] == "half done"
    assert get_user_or_none() is None
    assert get_request_context() is None
    persisted = json.dumps(await store.redis.hgetall(store.prefix + ":task:" + created.task_id))
    assert "secret-in-memory" not in persisted


async def test_cancel_ack_is_independent_of_actual_exit(service, store):
    started, caught, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def invoke():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            caught.set()
            await release.wait()
        return CallToolResult(content=[])

    service.config.concurrency = 1
    created = await service.submit(invoke, snapshot(), 3, "tool")
    await started.wait()
    await asyncio.wait_for(service.cancel(created.task_id, ""), 0.5)
    await caught.wait()
    assert service._slots == 1
    with pytest.raises(TaskError) as exc:
        await service.submit(invoke, snapshot(), 3, "tool")
    assert exc.value.reason == "capacity"
    release.set()
    result = await terminal(store, created.task_id)
    assert result.status == "completed"  # Cooperative cancellation is not guaranteed.
    await asyncio.sleep(0)


async def test_cancelled_requester_does_not_lose_committed_cancel(service, store, monkeypatch):
    started, committed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(60)
        return CallToolResult(content=[])

    created = await service.submit(invoke, snapshot(), 3, "tool")
    await started.wait()
    original = store.cancel

    async def pause_after_commit(*args):
        record = await original(*args)
        committed.set()
        await release.wait()
        return record

    monkeypatch.setattr(store, "cancel", pause_after_commit)
    requester = asyncio.create_task(service.cancel(created.task_id, ""))
    await committed.wait()
    requester.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await requester
    release.set()
    assert (await terminal(store, created.task_id)).status == "cancelled"


async def test_disconnected_submitter_does_not_cancel_accepted_work(service, store, monkeypatch):
    committed, release = asyncio.Event(), asyncio.Event()
    records = []
    effects = []
    original = store.create

    async def pause_after_create(*args):
        record = await original(*args)
        records.append(record)
        committed.set()
        await release.wait()
        return record

    monkeypatch.setattr(store, "create", pause_after_create)

    async def invoke():
        effects.append("once")
        return CallToolResult(content=[])

    requester = asyncio.create_task(service.submit(invoke, snapshot(), 3, "tool"))
    await committed.wait()
    requester.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await requester
    release.set()
    assert (await terminal(store, records[0].task_id)).status == "completed"
    assert effects == ["once"]


async def test_watchdog_operates_independently_of_hung_redis(service, store, monkeypatch):
    started = asyncio.Event()

    async def hung(*args):
        await asyncio.sleep(60)

    monkeypatch.setattr(store, "renew", hung)

    async def invoke():
        started.set()
        await asyncio.sleep(60)
        return CallToolResult(content=[])

    created = await service.submit(invoke, snapshot(), 3, "tool")
    await started.wait()
    result = await terminal(store, created.task_id)
    assert result.status == "failed"
    assert result.wire(1000).error["data"]["reason"] == "lease_lost"


async def test_overall_timeout_returns_existing_tool_error_policy(service, store):
    async def invoke():
        await asyncio.sleep(60)
        return CallToolResult(content=[])

    created = await service.submit(invoke, snapshot(), 0.5, "slow")
    result = await terminal(store, created.task_id)
    assert result.status == "completed"
    assert "timed out after 0.5s" in result.wire(1000).result["content"][0]["text"]


async def test_oversize_result_is_small_failure_and_does_not_leak_slot(service, store):
    service.config.max_result_bytes = 1024

    async def invoke():
        return CallToolResult(content=[TextContent(type="text", text="x" * 4096)])

    created = await service.submit(invoke, snapshot(), 3, "big")
    result = await terminal(store, created.task_id)
    assert result.status == "failed"
    assert result.wire(1000).error["data"]["reason"] == "output_limit"
    async with asyncio.timeout(1):
        while service._slots:
            await asyncio.sleep(0.01)
    assert service._executions == {}


async def test_shutdown_marks_interrupted_work_failed(service, store):
    started = asyncio.Event()

    async def invoke():
        started.set()
        await asyncio.sleep(60)
        return CallToolResult(content=[])

    created = await service.submit(invoke, snapshot(), 3, "tool")
    await started.wait()
    await service.close()
    result = await store.get(created.task_id, "")
    assert result.status == "failed"
    assert result.wire(1000).error["data"]["reason"] == "worker_shutdown"
    assert not service._executions
    with pytest.raises(TaskError, match="disabled"):
        await service.submit(invoke, snapshot(), 3, "tool")


async def test_drain_rejects_new_work_but_preserves_controls(service, store):
    async def invoke():
        await asyncio.sleep(60)
        return CallToolResult(content=[])

    created = await service.submit(invoke, snapshot(), 3, "tool")
    service.config.accept_new = False
    with pytest.raises(TaskError, match="disabled"):
        await service.submit(invoke, snapshot(), 3, "tool")
    await service.cancel(created.task_id, "")
    assert (await terminal(store, created.task_id)).status == "cancelled"
