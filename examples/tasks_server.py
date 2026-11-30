"""Run with CHUK_MCP_TASKS_REDIS_URL set and `tasks.enabled` true."""

import argparse
import asyncio

from chuk_mcp_runtime.common.mcp_tool_decorator import mcp_tool
from chuk_mcp_runtime.server.request_context import send_progress
from chuk_mcp_runtime.server.server import MCPServer


@mcp_tool(task=True, timeout=300)
async def generate_report(seconds: float = 2) -> str:
    """Build an example report, reporting status through the Tasks extension."""
    if not 0 <= seconds <= 60:
        raise ValueError("seconds must be between 0 and 60")
    for step in range(4):
        await asyncio.sleep(seconds / 4)
        await send_progress(step + 1, 4, f"Report step {step + 1}/4")
    return "Report complete"


async def main(port: int = 8000):
    await MCPServer(
        {
            "host": {"name": "tasks-example"},
            "server": {"type": "streamable-http"},
            "streamable-http": {"host": "127.0.0.1", "port": port},
            "artifacts": {
                "enabled": False,
                "storage_provider": "memory",
                "session_provider": "memory",
            },
            "tasks": {"enabled": True, "namespace": "tasks-example"},
        }
    ).serve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    asyncio.run(main(parser.parse_args().port))
