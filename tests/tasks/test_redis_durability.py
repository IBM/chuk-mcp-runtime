"""Kill/restart only an explicitly owned Redis process or labelled test container."""

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import uuid

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from chuk_mcp_runtime.tasks.store import RedisTaskStore
from chuk_mcp_runtime.types import TasksConfig

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.mark.parametrize("completed", [False, True])
async def test_acknowledged_state_survives_redis_kill(tmp_path, completed):
    binary = shutil.which("redis-server")
    container = os.getenv("CHUK_TASKS_TEST_REDIS_CONTAINER")
    child = None
    if binary:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        command = [
            binary,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--appendonly",
            "yes",
            "--appendfsync",
            "always",
            "--maxmemory-policy",
            "noeviction",
            "--dir",
            str(tmp_path),
        ]
        url = f"redis://127.0.0.1:{port}/0"
        child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif container:
        engine = os.getenv("CHUK_TASKS_TEST_CONTAINER_ENGINE", "podman")
        label = subprocess.check_output(
            [
                engine,
                "inspect",
                "--format",
                '{{ index .Config.Labels "io.chuk.tasks.validation" }}',
                container,
            ],
            text=True,
        ).strip()
        assert label == "true", "Durability tests require an explicitly labelled test Redis"
        url = os.environ["CHUK_TASKS_TEST_REDIS_URL"]
    else:
        pytest.skip("Install redis-server or supply an owned validation container for kill/restart")

    client = Redis.from_url(url)

    async def ready():
        async with asyncio.timeout(15):
            while True:
                try:
                    if await client.ping():
                        return
                except RedisError:
                    pass
                await asyncio.sleep(0.05)

    state = RedisTaskStore(TasksConfig(), url, "durability-" + uuid.uuid4().hex, "worker")
    try:
        await ready()
        created = await state.create("acknowledged", "token", "owner", 60)
        if completed:
            created = await state.finish(
                "acknowledged",
                "token",
                status="completed",
                result='{"resultType":"complete","content":[]}',
            )
        # No graceful shutdown or save command between acknowledgement and kill.
        if child:
            child.kill()
            child.wait(timeout=5)
            child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run([engine, "kill", container], check=True, capture_output=True)
            subprocess.run([engine, "start", container], check=True, capture_output=True)
        await ready()
        await state.redis.connection_pool.disconnect()
        restored = await state.get("acknowledged", "owner")
        assert restored.fields == created.fields
        assert await state.redis.hlen(state.keys()[1]) == 1
        assert await state.redis.hlen(state.keys()[0]) == 0
    finally:
        with contextlib.suppress(RedisError):
            keys = [key async for key in state.redis.scan_iter(match=state.prefix + ":*")]
            if keys:
                await state.redis.delete(*keys)
        await state.close()
        await client.aclose()
        if child:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
