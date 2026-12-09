"""Expired ownership must prevent the first user tool side effect."""

import asyncio
import contextlib
import time

import pytest
from mcp.types import CallToolResult

from chuk_mcp_runtime.common.mcp_tool_decorator import mcp_tool
from chuk_mcp_runtime.tasks.errors import TaskExecutionError, TaskStoreUnavailableError
from chuk_mcp_runtime.tasks.service import Execution
from tests.tasks.test_runtime_http import rpc_factory as rpc_factory
from tests.tasks.test_service import service as service
from tests.tasks.test_service import snapshot, terminal

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.mark.parametrize(
    ("reason", "lease_remaining", "deadline_remaining", "error"),
    [
        (None, 60, 60, None),
        ("user_cancel", 60, 60, asyncio.CancelledError),
        (None, -1, 60, TaskExecutionError),
        (None, 60, -1, TimeoutError),
    ],
    ids=["live", "cancelled", "expired-lease", "expired-deadline"],
)
async def test_pre_invocation_guard(reason, lease_remaining, deadline_remaining, error):
    now = time.monotonic()
    execution = Execution(
        "token", snapshot(), now + lease_remaining, now + deadline_remaining, reason=reason
    )
    if error is None:
        execution.check_active()
    else:
        with pytest.raises(error):
            execution.check_active()


async def test_delayed_start_reply_does_not_invoke_after_reaping(
    service, store, monkeypatch, tmp_path
):
    claimed, release = asyncio.Event(), asyncio.Event()
    effect = tmp_path / "delayed-start-effect"
    original_start = store.start

    async def delayed_start(*args):
        record = await original_start(*args)
        claimed.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # An earlier watchdog must still receive the deliberately stale reply.
            await release.wait()
        return record

    async def invoke():
        effect.write_text("called")
        return CallToolResult(content=[])

    monkeypatch.setattr(store, "start", delayed_start)
    try:
        created = await service.submit(invoke, snapshot(), 8, "delayed_start")
        async with asyncio.timeout(4):
            await claimed.wait()
        execution_task = service._executions[created.task_id].task
        record = await terminal(store, created.task_id)
        assert record.status == "failed"
        assert record.wire(1000).error["data"]["reason"] == "worker_lost"

        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(execution_task), 2)
        assert not effect.exists()
    finally:
        release.set()


@pytest.mark.parametrize("tool_kind", ["coroutine", "generator"])
async def test_session_validation_delay_does_not_start_user_tool_after_reaping(
    rpc_factory, monkeypatch, tmp_path, tool_kind
):
    validating, release = asyncio.Event(), asyncio.Event()
    effect = tmp_path / "session-validation-effect"

    if tool_kind == "coroutine":

        @mcp_tool(task=True, timeout=8)
        async def delayed_session_tool() -> str:
            effect.write_text("called")
            return "done"
    else:

        @mcp_tool(task=True, timeout=8)
        async def delayed_session_tool():
            effect.write_text("called")
            yield "done"

    overrides = {
        "lease_seconds": 2,
        "redis_timeout_seconds": 0.3,
        "heartbeat_seconds": 0.1,
        "reaper_seconds": 0.1,
        "retention_seconds": 5,
    }
    async with rpc_factory(overrides=overrides) as rpc:
        runtime = rpc.runtime
        task_service = runtime.task_service
        store = task_service.store
        original_validate = runtime.session_manager.validate_session

        async def delayed_validation(*args):
            valid = await original_validate(*args)
            validating.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # Framework setup can consume cooperative cancellation.
                    continue
            return valid

        async def unavailable_renew(*args):
            raise TaskStoreUnavailableError()

        monkeypatch.setattr(runtime.session_manager, "validate_session", delayed_validation)
        monkeypatch.setattr(store, "renew", unavailable_renew)
        try:
            reply = await rpc.call("tools/call", {"name": "delayed_session_tool", "arguments": {}})
            assert "result" in reply, reply
            task_id = reply["result"]["taskId"]
            async with asyncio.timeout(4):
                await validating.wait()
            execution_task = task_service._executions[task_id].task
            record = await terminal(store, task_id)
            assert record.status == "failed"
            assert record.wire(1000).error["data"]["reason"] == "worker_lost"

            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(execution_task), 2)
            assert not effect.exists()
        finally:
            release.set()
