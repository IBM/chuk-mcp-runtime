"""Redis task state, independent of artifact and session stores."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from typing import Any, Protocol

from chuk_mcp_runtime.tasks.errors import (
    TaskError,
    TaskExecutionError,
    TaskNotFoundError,
    TaskStoreUnavailableError,
)
from chuk_mcp_runtime.tasks.models import METADATA_RESERVATION, TaskRecord
from chuk_mcp_runtime.tasks.scripts import TRANSITION
from chuk_mcp_runtime.types import TasksConfig


class TaskStore(Protocol):
    async def create(self, task_id: str, token: str, owner: str, timeout: float) -> TaskRecord: ...
    async def get(self, task_id: str, owner: str) -> TaskRecord: ...
    async def cancel(self, task_id: str, owner: str) -> TaskRecord: ...
    async def start(self, task_id: str, token: str) -> TaskRecord: ...
    async def renew(self, task_id: str, token: str) -> TaskRecord: ...
    async def progress(self, task_id: str, token: str, message: str) -> TaskRecord: ...
    async def finish(self, task_id: str, token: str, **outcome: Any) -> TaskRecord: ...
    async def reap(self) -> int: ...
    async def close(self) -> None: ...


class RedisTaskStore:
    def __init__(self, config: TasksConfig, url: str, namespace: str, instance_id: str):
        # Create a Redis client only when Tasks are enabled. Redis exceptions must
        # never escape: they can expose credentials and anonymous handles.
        from redis.asyncio import Redis
        from redis.asyncio.retry import Retry
        from redis.backoff import NoBackoff

        self.config = config
        self.instance_id = instance_id
        digest = hashlib.sha256(namespace.encode()).hexdigest()
        self.prefix = f"chuk:tasks:{{{digest}}}"
        self.redis = Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=config.redis_timeout_seconds,
            socket_timeout=config.redis_timeout_seconds,
            retry=Retry(NoBackoff(), 0),
            retry_on_timeout=False,
        )

    def keys(self) -> list[str]:
        return [
            f"{self.prefix}:{suffix}"
            for suffix in ("journal", "allocations", "expiry", "leases", "rate")
        ]

    async def _operation(self, kind: str, **values: Any) -> dict[str, Any]:
        from redis.exceptions import RedisError

        payload = {"kind": kind, "instance_id": self.instance_id, **values}
        try:
            async with asyncio.timeout(self.config.redis_timeout_seconds):
                raw = await self.redis.eval(
                    TRANSITION,
                    5,
                    *self.keys(),
                    json.dumps(payload, ensure_ascii=False, allow_nan=False),
                    self.prefix,
                )
            reply = json.loads(raw)
        except (RedisError, TimeoutError, ValueError, OSError):
            raise TaskStoreUnavailableError() from None
        reason = reply["reason"]
        if reason == "terminal" and kind != "finish":
            raise TaskExecutionError("lease_lost", "Task execution is no longer authorized")
        if reason == "not_found":
            raise TaskNotFoundError()
        if reason in {"lease_lost", "already_started", "cancelled"}:
            raise TaskExecutionError(reason, "Task execution is no longer authorized")
        if reason not in {"ok", "terminal"}:
            messages = {
                "storage_capacity": "Task storage capacity exhausted",
                "rate_limit": "Task admission rate exceeded",
            }
            raise TaskError(reason, messages.get(reason, "Task state is unavailable"))
        return reply

    async def _record(self, kind: str, task_id: str, **values: Any) -> TaskRecord:
        reply = await self._operation(kind, task_id=task_id, **values)
        return TaskRecord(reply["record"])

    async def create(self, task_id: str, token: str, owner: str, timeout: float) -> TaskRecord:
        c = self.config
        try:
            return await self._record(
                "create",
                task_id,
                token=token,
                owner=owner,
                timeout_ms=max(1, math.ceil(timeout * 1000)),
                lease_ms=math.ceil(c.lease_seconds * 1000),
                retention_ms=math.ceil(c.retention_seconds * 1000),
                reservation=c.max_result_bytes + METADATA_RESERVATION,
                max_records=c.max_records,
                max_store_bytes=c.max_store_bytes,
                max_creations_per_second=c.max_creations_per_second,
            )
        except TaskStoreUnavailableError:
            # Reconcile this preallocated ID exactly once. There is no second
            # reservation, scheduling attempt, or invocation on uncertainty.
            try:
                return await self._record("confirm", task_id, token=token)
            except TaskError:
                raise TaskStoreUnavailableError() from None

    async def get(self, task_id: str, owner: str) -> TaskRecord:
        return await self._record("get", task_id, owner=owner)

    async def update(self, task_id: str, owner: str) -> TaskRecord:
        return await self._record("update", task_id, owner=owner)

    async def cancel(self, task_id: str, owner: str) -> TaskRecord:
        try:
            return await self._record("cancel", task_id, owner=owner)
        except TaskStoreUnavailableError:
            record = await self.get(task_id, owner)
            if record.cancelled or record.status != "working":
                return record
            raise TaskStoreUnavailableError() from None

    async def start(self, task_id: str, token: str) -> TaskRecord:
        return await self._record("start", task_id, token=token)

    async def renew(self, task_id: str, token: str) -> TaskRecord:
        return await self._record(
            "renew", task_id, token=token, lease_ms=math.ceil(self.config.lease_seconds * 1000)
        )

    async def progress(self, task_id: str, token: str, message: str) -> TaskRecord:
        message = message.encode()[: self.config.max_status_bytes].decode(errors="ignore")
        return await self._record("progress", task_id, token=token, message=message)

    async def finish(
        self,
        task_id: str,
        token: str,
        *,
        status: str,
        result: str = "",
        error: dict[str, Any] | None = None,
        message: str = "",
    ) -> TaskRecord:
        if status not in {"completed", "failed", "cancelled"}:
            raise TaskExecutionError("outcome", "Invalid task outcome")
        if (status == "completed" and not result) or (status == "failed" and not error):
            raise TaskExecutionError("outcome", "Task outcome is missing its payload")
        if (status != "completed" and result) or (status != "failed" and error):
            raise TaskExecutionError("outcome", "Task outcome contains an unexpected payload")
        if len(result.encode()) > self.config.max_result_bytes:
            raise TaskExecutionError("output_limit", "Task output exceeded its configured limit")
        if error and len(json.dumps(error, allow_nan=False).encode()) > min(
            self.config.max_result_bytes, 4096
        ):
            error = {
                "code": -32603,
                "message": "Task error details exceeded their configured limit",
                "data": {"reason": "output_limit"},
            }
        arguments = dict(
            token=token,
            status=status,
            result=result,
            error=json.dumps(error, separators=(",", ":")) if error else "",
            message=message.encode()[: self.config.max_status_bytes].decode(errors="ignore"),
        )
        try:
            return await self._record("finish", task_id, **arguments)
        except TaskStoreUnavailableError:
            # Conditional journal replay cannot overwrite a terminal record or
            # convert the same reservation twice.
            return await self._record("finish", task_id, **arguments)

    async def reap(self) -> int:
        return int((await self._operation("reap"))["count"])

    async def close(self) -> None:
        await self.redis.aclose()
