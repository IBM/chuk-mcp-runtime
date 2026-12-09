"""Real Redis fixtures; only task-specific namespaces are created and removed."""

import os
import uuid

import pytest
import pytest_asyncio

from chuk_mcp_runtime.tasks.store import RedisTaskStore
from chuk_mcp_runtime.types import TasksConfig


@pytest.fixture
def tasks_config():
    return TasksConfig(
        heartbeat_seconds=0.1,
        lease_seconds=2,
        redis_timeout_seconds=0.3,
        reaper_seconds=0.1,
        retention_seconds=1,
        shutdown_grace_seconds=0,
        max_creations_per_second=1000,
    )


@pytest_asyncio.fixture
async def store(tasks_config):
    url = os.getenv("CHUK_TASKS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set CHUK_TASKS_TEST_REDIS_URL to run real Redis task acceptance tests")
    state = RedisTaskStore(tasks_config, url, "pytest-" + uuid.uuid4().hex, "worker-a")
    await state.redis.ping()
    try:
        yield state
    finally:
        keys = [key async for key in state.redis.scan_iter(match=state.prefix + ":*")]
        if keys:
            await state.redis.delete(*keys)
        await state.close()


@pytest.fixture
def fast_config():
    """Short intervals for Redis-free unit tests of the task service."""
    return TasksConfig(
        heartbeat_seconds=0.02,
        lease_seconds=0.5,
        redis_timeout_seconds=0.05,
        reaper_seconds=0.02,
        retention_seconds=1,
        shutdown_grace_seconds=0,
        max_creations_per_second=1000,
        max_status_bytes=5,
    )
