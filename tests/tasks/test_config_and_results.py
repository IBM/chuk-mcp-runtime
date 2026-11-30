import asyncio

import pytest
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from chuk_mcp_runtime.common.mcp_tool_decorator import (
    ensure_tool_initialized,
    mcp_tool,
)
from chuk_mcp_runtime.common.openai_compatibility import create_openai_compatible_wrapper
from chuk_mcp_runtime.common.tool_results import (
    collect_result,
    normalize_result,
    serialize_task_result,
)
from chuk_mcp_runtime.tasks.errors import TaskExecutionError
from chuk_mcp_runtime.types import RuntimeConfig, TasksConfig


def test_disabled_default_and_transport_validation():
    assert not RuntimeConfig().tasks.enabled
    with pytest.raises(ValidationError, match="streamable-http"):
        RuntimeConfig.from_dict({"tasks": {"enabled": True}})
    with pytest.raises(ValidationError, match="lease"):
        TasksConfig(heartbeat_seconds=29)
    config = RuntimeConfig.from_dict(
        {
            "server": {"type": "streamable-http"},
            "tasks": {"enabled": True, "redis_url": "redis://user:secret@localhost:6379"},
        }
    )
    assert "secret" not in repr(config)
    assert "secret" not in str(config.to_dict())


@pytest.mark.asyncio
async def test_lazy_initialization_preserves_task_flag(clear_tools_registry):
    @mcp_tool("new", "test", 12, task=True)
    async def new() -> str:
        return "done"

    initialized = await ensure_tool_initialized("new")
    assert initialized._tool_task is True
    assert initialized._tool_timeout == 12
    assert await initialized() == "done"
    assert "task" not in initialized._mcp_tool.input_schema.get("properties", {})


def test_typed_results_preserve_all_fields():
    original = CallToolResult(
        content=[TextContent(type="text", text="done")],
        structured_content={"answer": 42},
        is_error=True,
        meta={"app/example": "value"},
    )
    assert normalize_result(original) is original
    encoded = serialize_task_result(original, 4096)
    assert '"structuredContent":{"answer":42}' in encoded
    assert '"isError":true' in encoded
    assert '"_meta":{"app/example":"value"}' in encoded
    with pytest.raises(TaskExecutionError):
        serialize_task_result(
            CallToolResult(content=[TextContent(type="text", text="a" * 4096)]), 1024
        )


@pytest.mark.asyncio
async def test_generator_limits_are_incremental():
    produced = []

    async def parts():
        for i in range(100):
            produced.append(i)
            yield "x"

    with pytest.raises(TaskExecutionError):
        await collect_result(parts(), TasksConfig(max_generator_items=2))
    assert produced == [0, 1, 2]


@pytest.mark.asyncio
async def test_generator_closes_on_cancellation():
    closed = asyncio.Event()

    async def parts():
        try:
            yield "start"
            await asyncio.sleep(60)
        finally:
            closed.set()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await collect_result(parts(), TasksConfig())
    assert closed.is_set()


@pytest.mark.asyncio
async def test_openai_alias_preserves_task_policy_and_generator(clear_tools_registry):
    @mcp_tool("application.chunks", timeout=30, task=True)
    async def parts():
        yield "one"
        yield "two"

    initialized = await ensure_tool_initialized("application.chunks")
    alias = await create_openai_compatible_wrapper("application.chunks", initialized)
    assert alias._tool_task is True
    assert alias._tool_timeout == 30
    assert [chunk async for chunk in alias()] == ["one", "two"]


@pytest.mark.asyncio
async def test_generator_serialization_failure_is_not_an_ordinary_tool_error():
    async def parts():
        yield object()

    with pytest.raises(TaskExecutionError) as exc:
        await collect_result(parts(), TasksConfig())
    assert exc.value.reason == "serialization"


@pytest.mark.parametrize("aliased", [False, True])
@pytest.mark.asyncio
async def test_generator_cleanup_is_awaited_before_collection_exits(clear_tools_registry, aliased):
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @mcp_tool("application.cleanup", task=True)
    async def parts():
        try:
            yield "one"
            yield "two"
        finally:
            entered.set()
            await release.wait()
            finished.set()

    initialized = await ensure_tool_initialized("application.cleanup")
    target = (
        await create_openai_compatible_wrapper("application.cleanup", initialized)
        if aliased
        else initialized
    )
    collector = asyncio.create_task(collect_result(target(), TasksConfig(max_generator_items=1)))
    await asyncio.wait_for(entered.wait(), 1)
    assert not collector.done()
    release.set()
    with pytest.raises(TaskExecutionError):
        await collector
    assert finished.is_set()
