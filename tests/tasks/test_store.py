import asyncio
import json
from pathlib import Path

import jsonschema
import pytest
from redis.exceptions import ResponseError

from chuk_mcp_runtime.tasks.errors import (
    TaskError,
    TaskExecutionError,
    TaskNotFoundError,
    TaskStoreUnavailableError,
)
from chuk_mcp_runtime.tasks.scripts import TRANSITION

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def test_creation_is_idempotent_and_wire_matches_released_schema(store):
    first = await store.create("first", "fence", "alice", 5)
    second = await store.create("first", "fence", "alice", 5)
    assert first == second
    assert await store.redis.hlen(store.keys()[1]) == 1
    schema = json.loads((Path(__file__).parent / "fixtures/tasks-2026-07-28.json").read_text())
    for name, payload in [
        ("CreateTaskResult", first.wire(1000, created=True)),
        ("GetTaskResult", first.wire(1000)),
    ]:
        jsonschema.validate(
            payload.model_dump(by_alias=True, exclude_none=True),
            {"$ref": f"#/$defs/{name}", "$defs": schema["$defs"]},
        )


async def test_start_claim_once_and_cannot_be_stolen(store):
    await store.create("first", "fence", "", 5)
    await store.start("first", "fence")
    with pytest.raises(TaskExecutionError, match="no longer authorized"):
        await store.start("first", "fence")
    with pytest.raises(TaskExecutionError):
        await store.renew("first", "wrong")


async def test_ownership_and_anonymous_capability(store):
    await store.create("private", "a", "issuer-alice", 5)
    for owner in ("", "other-issuer-alice", "bob"):
        with pytest.raises(TaskNotFoundError):
            await store.get("private", owner)
        with pytest.raises(TaskNotFoundError):
            await store.cancel("private", owner)
    await store.create("anonymous", "b", "", 5)
    assert (await store.get("anonymous", "any-caller-with-handle")).status == "working"


async def test_terminal_result_and_retention_are_immutable(store):
    record = await store.create("first", "fence", "", 5)
    await store.start("first", "fence")
    result = json.dumps({"content": [], "structuredContent": {"value": 7}, "isError": True})
    completed = await store.finish("first", "fence", status="completed", result=result)
    cancelled = await store.cancel("first", "")
    overwritten = await store.finish("first", "fence", status="cancelled")
    assert completed == cancelled == overwritten
    assert completed.wire(1000).result["isError"] is True
    assert int(completed.fields["expires_ms"]) == (
        int(completed.fields["updated_ms"]) + int(store.config.retention_seconds * 1000)
    )
    assert completed.wire(1000).ttl_ms < record.wire(1000).ttl_ms
    allocation = json.loads(await store.redis.hget(store.keys()[1], "first"))
    assert allocation["charge"] == len(result.encode()) + 65536
    assert await store.redis.hlen(store.keys()[1]) == 1


async def test_expired_lease_is_failed_without_touching_live_peer(store):
    await store.create("lost", "fence", "", 5)
    await store.create("live", "other", "", 5)
    await store.redis.hset(store.prefix + ":task:lost", "lease_ms", "1")
    await store.redis.zadd(store.keys()[3], {"lost": 1})
    assert await store.reap() == 1
    assert (await store.get("lost", "")).status == "failed"
    assert (await store.get("live", "")).status == "working"
    with pytest.raises(TaskExecutionError):
        await store.start("lost", "fence")


async def test_key_ttl_does_not_leak_allocation(store):
    await store.create("first", "fence", "", 5)
    await store.finish("first", "fence", status="cancelled")
    await store.redis.delete(store.prefix + ":task:first")
    assert await store.redis.hlen(store.keys()[1]) == 1
    allocation = json.loads(await store.redis.hget(store.keys()[1], "first"))
    allocation["expires_ms"] = 1
    await store.redis.hset(store.keys()[1], "first", json.dumps(allocation))
    await store.redis.delete(store.keys()[2])  # Reconciliation also repairs lost indexes.
    await store.reap()
    await store.reap()
    assert await store.redis.hlen(store.keys()[1]) == 0
    with pytest.raises(TaskNotFoundError):
        await store.get("first", "")


async def test_quotas_and_rate_reject_without_records(store):
    store.config.max_records = 1
    await store.create("first", "fence", "", 5)
    with pytest.raises(TaskError) as exc:
        await store.create("second", "other", "", 5)
    assert exc.value.reason == "storage_capacity"
    assert not await store.redis.exists(store.prefix + ":task:second")
    store.config.max_records = 100
    store.config.max_store_bytes = store.config.max_result_bytes + 65536
    with pytest.raises(TaskError, match="capacity"):
        await store.create("third", "third", "", 5)
    await store.finish("first", "fence", status="cancelled")
    store.config.max_store_bytes *= 10
    store.config.max_creations_per_second = 1
    outcomes = await asyncio.gather(
        *(store.create("rate-" + str(i), str(i), "", 5) for i in range(3)),
        return_exceptions=True,
    )
    assert any(isinstance(value, TaskError) and value.reason == "rate_limit" for value in outcomes)


async def test_lost_admission_reply_reconciles_same_id_once(store, monkeypatch):
    original = store._operation
    calls = []

    async def lost(kind, **values):
        calls.append(kind)
        reply = await original(kind, **values)
        if kind == "create":
            raise TaskStoreUnavailableError()
        return reply

    monkeypatch.setattr(store, "_operation", lost)
    assert (await store.create("first", "fence", "", 5)).status == "working"
    assert calls == ["create", "confirm"]
    assert await store.redis.hlen(store.keys()[1]) == 1


async def test_partial_creation_journal_is_repaired_before_read(store):
    await store.create("first", "fence", "", 5)
    record = await store.get("first", "")
    intent = {
        "version": 1,
        "fields": record.fields,
        "charge": int(record.fields["charge"]),
        "expires_ms": int(record.fields["expires_ms"]),
        "lease_ms": int(record.fields["lease_ms"]),
    }
    await store.redis.hset(store.keys()[0], "first", json.dumps(intent))
    await store.redis.hset(store.prefix + ":task:first", "ready", "0")
    await store.redis.hdel(store.keys()[1], "first")
    await store.redis.delete(store.keys()[2], store.keys()[3])
    repaired = await store.get("first", "")
    assert repaired.fields["ready"] == "1"
    assert await store.redis.hlen(store.keys()[1]) == 1
    assert await store.redis.hlen(store.keys()[0]) == 0


@pytest.mark.parametrize("operation", ["create", "finish"])
async def test_real_lua_error_after_partial_write_is_reconciled(store, monkeypatch, operation):
    if operation == "finish":
        await store.create("partial", "token", "", 5)
    original = store.redis.eval
    injected = False

    async def fail_once(script, number, *arguments):
        nonlocal injected
        payload = json.loads(arguments[-2])
        if payload["kind"] == operation and not injected:
            injected = True
            script = script.replace(
                "redis.call('HSET', key, 'ready', '1')",
                "error('injected after data and allocation writes')",
            )
        return await original(script, number, *arguments)

    monkeypatch.setattr(store.redis, "eval", fail_once)
    if operation == "create":
        result = await store.create("partial", "token", "", 5)
        assert result.status == "working"
    else:
        result = await store.finish("partial", "token", status="completed", result='{"content":[]}')
        assert result.status == "completed"
        assert result.wire(1000).result == {"content": []}
    assert injected
    assert result.fields["ready"] == "1"
    assert await store.redis.hlen(store.keys()[1]) == 1
    assert await store.redis.hlen(store.keys()[0]) == 0


async def test_unfamiliar_records_are_not_modified(store):
    await store.create("future", "fence", "", 5)
    key = store.prefix + ":task:future"
    await store.redis.hset(key, "schema_version", "2")
    before = await store.redis.hgetall(key)
    with pytest.raises(TaskStoreUnavailableError):
        await store.get("future", "")
    with pytest.raises(TaskStoreUnavailableError):
        await store.reap()
    assert await store.redis.hgetall(key) == before


async def test_expired_journal_does_not_resurrect_a_handle(store):
    record = await store.create("expired", "token", "", 5)
    intent = {
        "version": 1,
        "fields": record.fields,
        "charge": int(record.fields["charge"]),
        "expires_ms": 1,
        "lease_ms": 1,
    }
    await store.redis.hset(store.keys()[0], "expired", json.dumps(intent))
    await store.redis.delete(store.prefix + ":task:expired")
    with pytest.raises(TaskNotFoundError):
        await store.get("expired", "")
    assert await store.redis.hlen(store.keys()[1]) == 0
    assert await store.redis.hlen(store.keys()[0]) == 0


async def test_finalization_journal_restores_complete_metadata_after_key_loss(store):
    await store.create("partial", "token", "alice", 5)
    original = store.redis.eval

    # Capture a real finalization intent while leaving its application unfinished.
    script = TRANSITION.replace(
        "apply(id, intent)\nend\nlocal function remove",
        "error('injected before apply')\nend\nlocal function remove",
    )
    with pytest.raises(ResponseError, match="injected before apply"):
        await original(
            script,
            5,
            *store.keys(),
            json.dumps(
                {
                    "kind": "finish",
                    "instance_id": store.instance_id,
                    "task_id": "partial",
                    "token": "token",
                    "status": "completed",
                    "result": '{"content":[]}',
                    "error": "",
                    "message": "",
                }
            ),
            store.prefix,
        )
    assert await store.redis.hlen(store.keys()[0]) == 1
    await store.redis.delete(store.prefix + ":task:partial")
    restored = await store.get("partial", "alice")
    assert restored.status == "completed"
    assert restored.fields["owner"] == "alice"
    assert restored.fields["created_ms"]
    assert restored.wire(1000).result == {"content": []}


async def test_expired_handle_is_not_found(store):
    await store.create("first", "fence", "", 5)
    await store.finish("first", "fence", status="cancelled")
    await asyncio.sleep(store.config.retention_seconds + 0.05)
    with pytest.raises(TaskNotFoundError):
        await store.get("first", "")
    await store.reap()
    assert await store.redis.hlen(store.keys()[1]) == 0
