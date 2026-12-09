"""Python-side behavior of RedisTaskStore using scripted replies (no Redis server).

The Lua transitions are exercised against real Redis in the acceptance tests;
these cover payload shaping, reply mapping and failure reconciliation.
"""

import asyncio
import json

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from chuk_mcp_runtime.tasks.errors import (
    TaskError,
    TaskExecutionError,
    TaskNotFoundError,
    TaskStoreUnavailableError,
)
from chuk_mcp_runtime.tasks.store import RedisTaskStore
from chuk_mcp_runtime.types import TasksConfig

from .fakes import ScriptedRedis, record_fields, reply

pytestmark = pytest.mark.asyncio


def make_store(*replies, **config):
    store = RedisTaskStore(
        TasksConfig(redis_timeout_seconds=0.05, heartbeat_seconds=0.1, **config),
        "redis://127.0.0.1:1/0",
        "unit",
        "worker-a",
    )
    store.redis = ScriptedRedis(*replies)
    return store


def payload(store, index=0):
    return json.loads(store.redis.evals[index][7])


def ok(**fields):
    return reply("ok", record=record_fields(**fields))


async def test_namespace_is_hashed_into_a_single_cluster_slot():
    store = make_store()
    assert store.prefix.startswith("chuk:tasks:{") and "unit" not in store.prefix
    assert len(store.keys()) == 5
    assert all(key.startswith(store.prefix + ":") for key in store.keys())


async def test_create_sends_budgets_and_returns_record():
    store = make_store(ok())
    record = await store.create("t1", "tok", "owner", 1.2)
    sent = payload(store)
    assert (sent["kind"], sent["task_id"], sent["owner"], sent["token"]) == (
        "create",
        "t1",
        "owner",
        "tok",
    )
    assert sent["timeout_ms"] == 1200
    assert sent["instance_id"] == "worker-a"
    assert sent["max_records"] == store.config.max_records
    assert record.task_id == "t1"


async def test_create_reconciles_once_after_uncertain_failure():
    store = make_store(RedisConnectionError("secret-url"), ok())
    record = await store.create("t1", "tok", "owner", 1)
    assert record.status == "working"
    assert [json.loads(call[7])["kind"] for call in store.redis.evals] == ["create", "confirm"]


async def test_create_fails_closed_when_reconciliation_is_inconclusive():
    store = make_store(TimeoutError(), reply("incomplete"))
    with pytest.raises(TaskStoreUnavailableError) as exc:
        await store.create("t1", "tok", "owner", 1)
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize(
    ("reason", "message"),
    [("storage_capacity", "capacity"), ("rate_limit", "rate"), ("conflict", "unavailable")],
)
async def test_create_rejections_are_public_safe(reason, message):
    store = make_store(reply(reason))
    with pytest.raises(TaskError) as exc:
        await store.create("t1", "tok", "owner", 1)
    assert exc.value.reason == reason
    assert message in str(exc.value)
    assert len(store.redis.evals) == 1


async def test_get_maps_not_found():
    store = make_store(reply("not_found"))
    with pytest.raises(TaskNotFoundError):
        await store.get("t1", "owner")


async def test_update_reads_through_owner_scope():
    store = make_store(ok())
    await store.update("t1", "owner")
    assert payload(store)["kind"] == "update"


@pytest.mark.parametrize("reason", ["lease_lost", "already_started", "cancelled"])
async def test_execution_authorization_losses(reason):
    store = make_store(reply(reason))
    with pytest.raises(TaskExecutionError) as exc:
        await store.start("t1", "tok")
    assert exc.value.reason == reason


async def test_terminal_reply_is_lease_loss_except_for_finish():
    store = make_store(reply("terminal", record=record_fields(status="failed")))
    with pytest.raises(TaskExecutionError) as exc:
        await store.renew("t1", "tok")
    assert exc.value.reason == "lease_lost"
    store = make_store(reply("terminal", record=record_fields(status="cancelled")))
    record = await store.finish("t1", "tok", status="cancelled")
    assert record.status == "cancelled"


@pytest.mark.parametrize(
    "bad",
    [
        RedisConnectionError("redis://user:pw@host"),
        OSError("boom"),
        TimeoutError(),
        "not json",
    ],
)
async def test_transport_and_decode_failures_become_unavailable(bad):
    store = make_store(bad)
    with pytest.raises(TaskStoreUnavailableError) as exc:
        await store.get("t1", "owner")
    assert exc.value.__cause__ is None
    assert "pw" not in str(exc.value)


async def test_hung_redis_is_bounded_by_the_configured_timeout():
    async def hang():
        await asyncio.sleep(60)

    store = make_store(hang)
    with pytest.raises(TaskStoreUnavailableError):
        await asyncio.wait_for(store.get("t1", "owner"), 1)


async def test_cancel_reports_state_when_ack_is_lost_but_cancel_landed():
    store = make_store(OSError(), ok(cancel_requested="1"))
    record = await store.cancel("t1", "owner")
    assert record.cancelled


async def test_cancel_reports_terminal_state_when_ack_is_lost():
    store = make_store(OSError(), ok(status="completed"))
    assert (await store.cancel("t1", "owner")).status == "completed"


async def test_cancel_is_unavailable_when_outcome_is_unknown():
    store = make_store(OSError(), ok())
    with pytest.raises(TaskStoreUnavailableError):
        await store.cancel("t1", "owner")


async def test_renew_and_progress_payloads():
    store = make_store(ok(), ok(), lease_seconds=3)
    await store.renew("t1", "tok")
    assert payload(store, 0)["lease_ms"] == 3000
    await store.progress("t1", "tok", "héllo wörld" * 1000)
    assert len(payload(store, 1)["message"].encode()) <= store.config.max_status_bytes


async def test_progress_truncation_never_splits_a_character():
    store = make_store(ok(), max_status_bytes=2)
    await store.progress("t1", "tok", "é€")
    assert payload(store)["message"] == "é"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"status": "weird"}, "outcome"),
        ({"status": "completed"}, "outcome"),
        ({"status": "failed"}, "outcome"),
        ({"status": "failed", "error": {"a": 1}, "result": "x"}, "outcome"),
        ({"status": "cancelled", "result": "x"}, "outcome"),
        ({"status": "completed", "result": "x", "error": {"a": 1}}, "outcome"),
        ({"status": "completed", "result": "x" * 2048}, "output_limit"),
    ],
)
async def test_finish_validates_outcomes_before_touching_redis(kwargs, reason):
    store = make_store(max_result_bytes=1024)
    with pytest.raises(TaskExecutionError) as exc:
        await store.finish("t1", "tok", **kwargs)
    assert exc.value.reason == reason
    assert store.redis.evals == []


async def test_finish_serializes_error_and_truncates_message():
    store = make_store(ok(status="failed"), max_status_bytes=4)
    await store.finish("t1", "tok", status="failed", error={"code": 1}, message="abcdefgh")
    sent = payload(store)
    assert sent["error"] == '{"code":1}'
    assert sent["message"] == "abcd"
    assert sent["status"] == "failed"


async def test_finish_replaces_oversized_error_details():
    store = make_store(ok(status="failed"), max_result_bytes=1024)
    await store.finish("t1", "tok", status="failed", error={"blob": "x" * 5000})
    error = json.loads(payload(store)["error"])
    assert error["data"] == {"reason": "output_limit"}


async def test_finish_replays_once_after_uncertain_failure():
    store = make_store(OSError(), ok(status="completed"))
    record = await store.finish("t1", "tok", status="completed", result="{}")
    assert record.status == "completed"
    assert payload(store, 0) == payload(store, 1)


async def test_finish_gives_up_after_one_replay():
    store = make_store(OSError(), OSError())
    with pytest.raises(TaskStoreUnavailableError):
        await store.finish("t1", "tok", status="completed", result="{}")
    assert len(store.redis.evals) == 2


async def test_reap_returns_count_and_close_closes_client():
    store = make_store(reply("ok", count=3))
    assert await store.reap() == 3
    await store.close()
    assert store.redis.closed
