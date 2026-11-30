"""Public SDK integration for the released, per-request Tasks extension."""

from __future__ import annotations

from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import MCP_NAME_HEADER, decode_header_value
from mcp.types.version import MODERN_PROTOCOL_VERSIONS
from mcp_types.jsonrpc import HEADER_MISMATCH

from chuk_mcp_runtime.tasks import TASKS_EXTENSION
from chuk_mcp_runtime.tasks.context import caller_identity
from chuk_mcp_runtime.tasks.errors import TaskError
from chuk_mcp_runtime.tasks.models import TaskParams, UpdateTaskParams
from chuk_mcp_runtime.tasks.service import TaskService


def capable(ctx: Any) -> bool:
    if getattr(ctx, "protocol_version", None) not in MODERN_PROTOCOL_VERSIONS:
        return False
    meta: Any = getattr(ctx, "meta", None)
    if hasattr(meta, "model_dump"):
        meta = meta.model_dump(by_alias=True, exclude_none=True)
    if not isinstance(meta, dict):
        return False
    capabilities = meta.get("io.modelcontextprotocol/clientCapabilities", {})
    if not isinstance(capabilities, dict):
        return False
    extensions = capabilities.get("extensions", {})
    return isinstance(extensions, dict) and isinstance(extensions.get(TASKS_EXTENSION), dict)


def _require_task_capability(ctx: Any) -> None:
    if not capable(ctx):
        raise MCPError(
            code=-32021,
            message="Missing required client capability",
            data={"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
        )


def require_task_request(ctx: Any, task_id: str) -> None:
    if getattr(ctx, "protocol_version", None) not in MODERN_PROTOCOL_VERSIONS:
        raise MCPError(code=-32601, message="Method not found")
    _require_task_capability(ctx)
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", {})
    header = headers.get(MCP_NAME_HEADER) if headers is not None else None
    if header is None or decode_header_value(header) != task_id:
        raise MCPError(code=HEADER_MISMATCH, message="Mcp-Name must match the taskId")


def protocol_error(error: TaskError) -> MCPError:
    return MCPError(code=error.code, message=str(error), data={"reason": error.reason})


def register_tasks(server: Any, service: TaskService) -> None:
    server.extensions[TASKS_EXTENSION] = {}

    async def task_subscription_capability(
        ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if (
            ctx.request_id is not None
            and ctx.method == "subscriptions/listen"
            and ctx.protocol_version in MODERN_PROTOCOL_VERSIONS
        ):
            notifications = (ctx.params or {}).get("notifications")
            if isinstance(notifications, dict) and "taskIds" in notifications:
                _require_task_capability(ctx)
        return await call_next(ctx)

    # Validate before method lookup without advertising an unsupported subscription handler.
    server.middleware.append(task_subscription_capability)

    async def get(ctx: Any, params: TaskParams):
        require_task_request(ctx, params.task_id)
        try:
            owner, _ = caller_identity()
            record = await service.store.get(params.task_id, owner)
            return record.wire(service.config.poll_interval_ms)
        except TaskError as exc:
            raise protocol_error(exc) from None

    async def cancel(ctx: Any, params: TaskParams):
        require_task_request(ctx, params.task_id)
        try:
            owner, _ = caller_identity()
            await service.cancel(params.task_id, owner)
            return {"resultType": "complete"}
        except TaskError as exc:
            raise protocol_error(exc) from None

    async def update(ctx: Any, params: UpdateTaskParams):
        require_task_request(ctx, params.task_id)
        try:
            owner, _ = caller_identity()
            await service.store.get(params.task_id, owner)
            # V1 issues no inputRequests, so every inputResponses key is stale
            # or unknown. SEP-2663 says to ignore these without executing work.
            return {"resultType": "complete"}
        except TaskError as exc:
            raise protocol_error(exc) from None

    server.add_request_handler("tasks/get", TaskParams, get)
    server.add_request_handler("tasks/cancel", TaskParams, cancel)
    server.add_request_handler("tasks/update", UpdateTaskParams, update)
