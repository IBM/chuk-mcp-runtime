"""Shared inline/background result conversion, retaining existing text formats."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from mcp.types import CallToolResult, EmbeddedResource, ImageContent, TextContent

from chuk_mcp_runtime.tasks.errors import TaskExecutionError
from chuk_mcp_runtime.types import TasksConfig

CONTENT_TYPES = (TextContent, ImageContent, EmbeddedResource)


def normalize_result(result: Any) -> CallToolResult:
    if isinstance(result, CallToolResult):
        return result
    if isinstance(result, list) and all(isinstance(r, CONTENT_TYPES) for r in result):
        return CallToolResult(content=result)
    if isinstance(result, str):
        return CallToolResult(content=[TextContent(type="text", text=result)])
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, indent=2))])


async def collect_result(
    generator: AsyncIterator[Any], limits: TasksConfig | None = None
) -> CallToolResult:
    chunks: list[Any] = []
    size = 0
    try:
        async for part in generator:
            try:
                if isinstance(part, CONTENT_TYPES):
                    item = part
                elif isinstance(part, str):
                    item = TextContent(type="text", text=part)
                elif isinstance(part, dict) and "delta" in part:
                    item = TextContent(type="text", text=part["delta"])
                else:
                    item = TextContent(type="text", text=json.dumps(part, ensure_ascii=False))
                if limits:
                    size += len(item.model_dump_json(by_alias=True).encode())
                    if len(chunks) >= limits.max_generator_items or size > limits.max_result_bytes:
                        raise TaskExecutionError(
                            "output_limit", "Task output exceeded its configured limit"
                        )
            except (TypeError, ValueError) as exc:
                if limits:
                    raise TaskExecutionError(
                        "serialization", "Task result could not be serialized"
                    ) from exc
                raise
            chunks.append(item)
    finally:
        await generator.aclose()  # type: ignore[attr-defined]
    return CallToolResult(
        content=chunks or [TextContent(type="text", text="No output from streaming tool")]
    )


def serialize_task_result(result: CallToolResult, limit: int) -> str:
    try:
        data = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        data["resultType"] = "complete"
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TaskExecutionError("serialization", "Task result could not be serialized") from exc
    if len(encoded.encode()) > limit:
        raise TaskExecutionError("output_limit", "Task output exceeded its configured limit")
    return encoded
