"""In-memory stand-ins so Tasks logic can be unit tested without Redis.

``FakeTaskStore`` implements the ``TaskStore`` protocol with the same observable
semantics as the Lua transitions (token/lease checks, owner scoping, terminal
immutability). ``ScriptedRedis`` replays canned ``eval`` replies for exercising the
Python side of ``RedisTaskStore``. The Lua script itself is covered by the real
Redis acceptance tests.
"""

import json
import time
from typing import Any

from chuk_mcp_runtime.tasks.errors import (
    TaskExecutionError,
    TaskNotFoundError,
)
from chuk_mcp_runtime.tasks.models import TaskRecord


class FakeTaskStore:
    def __init__(self, retention_ms: int = 60_000):
        self.records: dict[str, dict[str, str]] = {}
        self.retention_ms = retention_ms
        self.calls: list[tuple[str, tuple, dict]] = []
        # Persistent failure injection: operation name -> exception to raise.
        self.errors: dict[str, BaseException] = {}
        self.closed = False
        self.reaped = 0

    def _enter(self, op: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((op, args, kwargs))
        if op in self.errors:
            raise self.errors[op]

    def count(self, op: str) -> int:
        return sum(1 for call in self.calls if call[0] == op)

    @staticmethod
    def _now() -> int:
        return int(time.time() * 1000)

    def _owned(self, task_id: str, owner: str) -> dict[str, str]:
        fields = self.records.get(task_id)
        if fields is None or (fields["owner"] and fields["owner"] != owner):
            raise TaskNotFoundError()
        return fields

    def _leased(self, task_id: str, token: str) -> dict[str, str]:
        fields = self.records.get(task_id)
        if fields is None:
            raise TaskNotFoundError()
        if fields["token"] != token:
            raise TaskExecutionError("lease_lost", "Task execution is no longer authorized")
        if fields["status"] != "working":
            raise TaskExecutionError("lease_lost", "Task execution is no longer authorized")
        return fields

    async def create(self, task_id: str, token: str, owner: str, timeout: float) -> TaskRecord:
        self._enter("create", task_id, token, owner, timeout)
        now = self._now()
        self.records[task_id] = {
            "schema_version": "1",
            "task_id": task_id,
            "owner": owner,
            "token": token,
            "status": "working",
            "created_ms": str(now),
            "updated_ms": str(now),
            "expires_ms": str(now + int(timeout * 1000) + self.retention_ms),
            "started": "0",
            "cancel_requested": "0",
            "status_message": "",
            "result": "",
            "error": "",
        }
        return TaskRecord(dict(self.records[task_id]))

    async def get(self, task_id: str, owner: str) -> TaskRecord:
        self._enter("get", task_id, owner)
        return TaskRecord(dict(self._owned(task_id, owner)))

    async def cancel(self, task_id: str, owner: str) -> TaskRecord:
        self._enter("cancel", task_id, owner)
        fields = self._owned(task_id, owner)
        if fields["status"] == "working":
            fields["cancel_requested"] = "1"
            fields["updated_ms"] = str(self._now())
        return TaskRecord(dict(fields))

    async def start(self, task_id: str, token: str) -> TaskRecord:
        self._enter("start", task_id, token)
        fields = self._leased(task_id, token)
        if fields["started"] == "1":
            raise TaskExecutionError("already_started", "Task execution is no longer authorized")
        if fields["cancel_requested"] == "1":
            raise TaskExecutionError("cancelled", "Task execution is no longer authorized")
        fields["started"] = "1"
        return TaskRecord(dict(fields))

    async def renew(self, task_id: str, token: str) -> TaskRecord:
        self._enter("renew", task_id, token)
        return TaskRecord(dict(self._leased(task_id, token)))

    async def progress(self, task_id: str, token: str, message: str) -> TaskRecord:
        self._enter("progress", task_id, token, message)
        fields = self._leased(task_id, token)
        fields["status_message"] = message
        return TaskRecord(dict(fields))

    async def finish(self, task_id: str, token: str, **outcome: Any) -> TaskRecord:
        self._enter("finish", task_id, token, **outcome)
        fields = self.records.get(task_id)
        if fields is None:
            raise TaskNotFoundError()
        if fields["token"] != token:
            raise TaskExecutionError("lease_lost", "Task execution is no longer authorized")
        if fields["status"] == "working":
            fields["status"] = outcome["status"]
            fields["result"] = outcome.get("result", "")
            error = outcome.get("error")
            fields["error"] = json.dumps(error) if error else ""
            fields["status_message"] = outcome.get("message") or fields["status_message"]
            fields["updated_ms"] = str(self._now())
        return TaskRecord(dict(fields))

    async def reap(self) -> int:
        self._enter("reap")
        self.reaped += 1
        return 0

    async def close(self) -> None:
        self._enter("close")
        self.closed = True


class ScriptedRedis:
    """Replays queued ``eval`` replies; exceptions in the queue are raised."""

    def __init__(self, *replies: Any):
        self.replies = list(replies)
        self.evals: list[tuple[Any, ...]] = []
        self.closed = False

    async def eval(self, *args: Any) -> Any:
        self.evals.append(args)
        item = self.replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return await item()
        return item

    async def aclose(self) -> None:
        self.closed = True


def reply(reason: str = "ok", **extra: Any) -> str:
    return json.dumps({"reason": reason, "now_ms": 0, **extra})


def record_fields(**overrides: str) -> dict[str, str]:
    base = {
        "schema_version": "1",
        "task_id": "t1",
        "owner": "",
        "status": "working",
        "created_ms": "1000",
        "updated_ms": "2000",
        "expires_ms": "61000",
        "cancel_requested": "0",
        "status_message": "",
        "result": "",
        "error": "",
    }
    base.update(overrides)
    return base
