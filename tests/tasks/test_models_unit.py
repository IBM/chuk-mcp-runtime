"""Redis-free tests for wire models and the public-safe error types."""

import json

from chuk_mcp_runtime.tasks.errors import (
    TaskError,
    TaskExecutionError,
    TaskNotFoundError,
    TaskStoreUnavailableError,
)
from chuk_mcp_runtime.tasks.models import TaskParams, TaskRecord, UpdateTaskParams, timestamp

from .fakes import record_fields


def test_timestamp_is_utc_iso():
    assert timestamp(0) == "1970-01-01T00:00:00+00:00"


def test_record_properties():
    record = TaskRecord(record_fields(cancel_requested="1"))
    assert record.task_id == "t1"
    assert record.status == "working"
    assert record.cancelled
    assert not TaskRecord(record_fields()).cancelled
    assert not TaskRecord({"task_id": "x", "status": "working"}).cancelled


def test_wire_complete_includes_result_and_error():
    result = json.dumps({"resultType": "complete", "content": []})
    error = json.dumps({"code": -32603, "message": "boom"})
    done = TaskRecord(
        record_fields(status="completed", result=result, status_message="finished")
    ).wire(250)
    assert done.result_type == "complete"
    assert done.result == {"resultType": "complete", "content": []}
    assert done.status_message == "finished"
    assert done.poll_interval_ms == 250
    assert done.ttl_ms == 60000
    assert done.created_at == "1970-01-01T00:00:01+00:00"
    failed = TaskRecord(record_fields(status="failed", error=error)).wire(250)
    assert failed.error == {"code": -32603, "message": "boom"}
    assert failed.result is None


def test_wire_created_hides_payloads_and_empty_message():
    record = TaskRecord(record_fields(result='{"a": 1}', error='{"b": 2}'))
    created = record.wire(1000, created=True)
    assert created.result_type == "task"
    assert created.result is None
    assert created.error is None
    assert created.status_message is None


def test_params_use_wire_aliases():
    assert TaskParams.model_validate({"taskId": "abc"}).task_id == "abc"
    update = UpdateTaskParams.model_validate({"taskId": "abc", "inputResponses": {"k": 1}})
    assert update.input_responses == {"k": 1}


def test_error_types_are_public_safe():
    base = TaskError("why", "message")
    assert base.error_data() == {"code": -32000, "message": "message", "data": {"reason": "why"}}
    missing = TaskNotFoundError()
    assert (missing.code, missing.reason) == (-32602, "not_found")
    assert str(TaskStoreUnavailableError()) == "Task storage is unavailable"
    assert TaskStoreUnavailableError().reason == "backend_unavailable"
    execution = TaskExecutionError("lease_lost", "gone")
    assert execution.code == -32603
    assert execution.error_data()["data"] == {"reason": "lease_lost"}
