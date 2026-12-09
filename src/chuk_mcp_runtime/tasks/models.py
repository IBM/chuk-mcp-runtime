"""Released SEP-2663 wire shapes and the private schema-v1 record."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from mcp.types import RequestParams
from pydantic import BaseModel, ConfigDict, Field

TaskStatus = Literal["working", "completed", "failed", "cancelled"]
TERMINAL = frozenset({"completed", "failed", "cancelled"})
SCHEMA_VERSION = 1
METADATA_RESERVATION = 65536


class TaskParams(RequestParams):
    task_id: str = Field(alias="taskId", min_length=1, max_length=128)


class UpdateTaskParams(TaskParams):
    input_responses: dict[str, Any] = Field(alias="inputResponses")


class TaskResult(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    result_type: str = Field(alias="resultType")
    task_id: str = Field(alias="taskId")
    status: TaskStatus
    created_at: str = Field(alias="createdAt")
    last_updated_at: str = Field(alias="lastUpdatedAt")
    ttl_ms: int = Field(alias="ttlMs")
    poll_interval_ms: int = Field(alias="pollIntervalMs")
    status_message: str | None = Field(default=None, alias="statusMessage")
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


def timestamp(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).isoformat()


@dataclass(frozen=True)
class TaskRecord:
    fields: dict[str, str]

    @property
    def task_id(self) -> str:
        return self.fields["task_id"]

    @property
    def status(self) -> str:
        return self.fields["status"]

    @property
    def cancelled(self) -> bool:
        return self.fields.get("cancel_requested") == "1"

    def wire(self, poll_interval_ms: int, *, created: bool = False) -> TaskResult:
        f = self.fields
        return TaskResult.model_validate(
            {
                "resultType": "task" if created else "complete",
                "taskId": self.task_id,
                "status": f["status"],
                "createdAt": timestamp(int(f["created_ms"])),
                "lastUpdatedAt": timestamp(int(f["updated_ms"])),
                "ttlMs": int(f["expires_ms"]) - int(f["created_ms"]),
                "pollIntervalMs": poll_interval_ms,
                "statusMessage": f.get("status_message") or None,
                "result": json.loads(f["result"]) if f.get("result") and not created else None,
                "error": json.loads(f["error"]) if f.get("error") and not created else None,
            }
        )
