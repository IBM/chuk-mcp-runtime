"""Minimal polling Tasks extension using public MCP 2 client APIs only."""

import argparse
import asyncio
from typing import Any, Literal

from mcp import Client
from mcp.client import ClaimContext, ClientExtension, ResultClaim
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ErrorData, Request, Result
from pydantic import Field

from chuk_mcp_runtime.tasks import TASKS_EXTENSION
from chuk_mcp_runtime.tasks.models import TaskParams


class TaskHandle(Result):
    result_type: Literal["task"] = Field(default="task", alias="resultType")
    task_id: str = Field(alias="taskId")
    poll_interval_ms: int = Field(default=1000, alias="pollIntervalMs")


class TaskDetails(Result):
    status: Literal["working", "completed", "failed", "cancelled"]
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class GetTaskRequest(Request[TaskParams, Literal["tasks/get"]]):
    method: Literal["tasks/get"] = "tasks/get"
    params: TaskParams
    # The SDK stamps both Mcp-Method and the extension's Mcp-Name routing field.
    name_param = "taskId"


class TasksPolling(ClientExtension):
    identifier = TASKS_EXTENSION

    def claims(self):
        return [ResultClaim(result_type="task", model=TaskHandle, resolve=self.resolve)]

    async def resolve(self, handle: TaskHandle, context: ClaimContext) -> CallToolResult:
        while True:
            await asyncio.sleep(max(0.001, handle.poll_interval_ms / 1000))
            task = await context.session.send_request(
                GetTaskRequest(params=TaskParams(taskId=handle.task_id)),
                TaskDetails,
                request_read_timeout_seconds=context.read_timeout_seconds,
            )
            if task.status == "completed":
                return CallToolResult.model_validate(task.result)
            if task.status == "failed":
                raise MCPError.from_error_data(ErrorData.model_validate(task.error))
            if task.status == "cancelled":
                raise RuntimeError("Task cancelled")


async def main(url: str):
    async with Client(url, extensions=[TasksPolling()]) as client:
        result = await client.call_tool("generate_report", {"seconds": 2})
        for content in result.content:
            if content.type == "text":
                print(content.text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000/mcp/")
    asyncio.run(main(parser.parse_args().url))
