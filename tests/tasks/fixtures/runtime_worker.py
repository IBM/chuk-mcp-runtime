"""An actual CHUK/SDK/HTTP process, without pytest's session/artifact mocks."""

import asyncio
import os
from pathlib import Path

from mcp.types import CallToolResult, TextContent

from chuk_mcp_runtime.common.mcp_tool_decorator import mcp_tool
from chuk_mcp_runtime.server.request_context import send_progress
from chuk_mcp_runtime.server.server import MCPServer
from chuk_mcp_runtime.session.native_session_management import get_user_or_none, require_session

runtime = None


@mcp_tool(task=True, timeout=20)
async def effect(marker: str = "effect", delay: float = 10) -> CallToolResult:
    with Path(os.environ["CHUK_TASK_TEST_EFFECT_PATH"]).open("a") as output:
        output.write(marker + "\n")
        output.flush()
        os.fsync(output.fileno())
    await send_progress(1, 2, "external effect committed")
    await asyncio.sleep(delay)
    return CallToolResult(
        content=[TextContent(type="text", text="done")],
        structured_content={"session": require_session(), "user": get_user_or_none()},
    )


@mcp_tool(task=True)
async def artifact() -> CallToolResult:
    session_id, user = require_session(), get_user_or_none()
    artifact_id = await runtime.artifact_store.store(
        data=b"background artifact",
        mime="text/plain",
        summary="Task context acceptance",
        session_id=session_id,
        user_id=user,
        scope="user" if user else "session",
    )
    content = await runtime.artifact_store.retrieve(
        artifact_id, session_id=session_id, user_id=user
    )
    return CallToolResult(
        content=[TextContent(type="text", text=content.decode())],
        structured_content={"session": session_id, "user": user},
    )


async def main():
    global runtime
    # Fast lease expiry is only needed by the crash recovery scenario.
    recovery_timing = (
        {
            "heartbeat_seconds": 0.1,
            "reaper_seconds": 0.1,
            "lease_seconds": 1,
            "redis_timeout_seconds": 0.2,
        }
        if os.getenv("CHUK_TASK_TEST_FAST_RECOVERY") == "1"
        else {}
    )
    runtime = MCPServer(
        {
            "host": {"name": os.environ["CHUK_TASK_TEST_HOST_NAME"]},
            "server": {
                "type": "streamable-http",
                "auth": "bearer" if os.getenv("CHUK_TASK_TEST_AUTH") else None,
            },
            "streamable-http": {
                "host": "127.0.0.1",
                "port": int(os.environ["CHUK_TASK_TEST_PORT"]),
            },
            "logging": {"level": "ERROR", "quiet_libraries": True},
            "sessions": {"sandbox_id": "task-process-acceptance"},
            "artifacts": {
                "enabled": True,
                "storage_provider": "memory",
                "session_provider": "memory",
            },
            "tasks": {
                "enabled": True,
                **recovery_timing,
                "shutdown_grace_seconds": 0,
                "max_creations_per_second": 1000,
            },
        }
    )
    await runtime.serve()


if __name__ == "__main__":
    asyncio.run(main())
