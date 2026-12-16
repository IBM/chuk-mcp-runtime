"""TCP and independent processes prove shared control and absence of replay."""

import asyncio
import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from mcp import Client

from chuk_mcp_runtime.common import verify_credentials as credentials
from chuk_mcp_runtime.tasks.store import RedisTaskStore
from chuk_mcp_runtime.types import TasksConfig
from examples.tasks_client import TasksPolling
from tests.tasks.test_runtime_http import RPC

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest_asyncio.fixture
async def processes(tmp_path):
    url = os.getenv("CHUK_TASKS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set CHUK_TASKS_TEST_REDIS_URL for real process recovery")
    host_name = "process-" + uuid.uuid4().hex
    effect_path = tmp_path / "external-effects.txt"
    worker = Path(__file__).parent / "fixtures/runtime_worker.py"
    logs = []
    children = []

    async def start(*, authenticated=False, port=None, fast_recovery=False):
        port = port or free_port()
        env = {
            **os.environ,
            "TASKS_REDIS_URL": url,
            "CHUK_TASK_TEST_PORT": str(port),
            "CHUK_TASK_TEST_HOST_NAME": host_name,
            "CHUK_TASK_TEST_EFFECT_PATH": str(effect_path),
            "CHUK_TASK_TEST_FAST_RECOVERY": "1" if fast_recovery else "0",
            "JWT_SECRET_KEY": credentials.JWT_SECRET_KEY,
            "JWT_ALGORITHM": credentials.JWT_ALGORITHM,
            "JWT_ALLOWED_ALGORITHMS": ",".join(credentials.JWT_ALLOWED_ALGORITHMS),
        }
        if authenticated:
            env["CHUK_TASK_TEST_AUTH"] = "1"
        else:
            env.pop("CHUK_TASK_TEST_AUTH", None)
        log = (tmp_path / f"worker-{len(children)}.log").open("w+")
        logs.append(log)
        child = subprocess.Popen([sys.executable, str(worker)], env=env, stdout=log, stderr=log)
        children.append(child)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=1) as client:
            async with asyncio.timeout(15):
                while True:
                    if child.poll() is not None:
                        log.seek(0)
                        pytest.fail("Runtime failed to start:\n" + log.read()[-4000:])
                    try:
                        if (await client.get("/health")).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.05)
        return child, port

    try:
        yield start, effect_path
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        for log in logs:
            # Pytest includes this captured stderr when the test fails.
            log.seek(0)
            print(f"\n--- {Path(log.name).name} ---\n{log.read()[-4000:]}", file=sys.stderr)
            log.close()
        state = RedisTaskStore(TasksConfig(), url, host_name, "cleanup")
        keys = [key async for key in state.redis.scan_iter(match=state.prefix + ":*")]
        if keys:
            await state.redis.delete(*keys)
        await state.close()


async def wait_effect(path, marker):
    async with asyncio.timeout(5):
        while not path.exists() or marker not in path.read_text().splitlines():
            await asyncio.sleep(0.01)


async def test_two_processes_remote_cancel_and_crash_without_replay(processes):
    start, effect_path = processes
    child_a, port_a = await start(fast_recovery=True)
    _, port_b = await start(fast_recovery=True)
    async with (
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port_a}", timeout=5) as client_a,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port_b}", timeout=5) as client_b,
    ):
        a, b = RPC(client_a, None), RPC(client_b, None)
        created = await a.call(
            "tools/call", {"name": "effect", "arguments": {"marker": "cancelled"}}
        )
        assert "result" in created, created
        first = created["result"]["taskId"]
        await wait_effect(effect_path, "cancelled")
        assert (await b.call("tasks/get", {"taskId": first}))["result"]["status"] == "working"
        update = await b.call("tasks/update", {"taskId": first, "inputResponses": {"unknown": {}}})
        assert update["result"]["resultType"] == "complete"
        assert effect_path.read_text().splitlines().count("cancelled") == 1
        ack = await b.call("tasks/cancel", {"taskId": first})
        assert ack["result"]["resultType"] == "complete"
        assert "status" not in ack["result"]
        assert (await b.terminal(first))["status"] == "cancelled"

        created = await a.call("tools/call", {"name": "effect", "arguments": {"marker": "crashed"}})
        second = created["result"]["taskId"]
        await wait_effect(effect_path, "crashed")
        child_a.kill()
        child_a.wait(timeout=5)
        lost = await b.terminal(second)
        assert lost["status"] == "failed"
        assert lost["error"]["data"]["reason"] == "worker_lost"
        _, restarted_port = await start(port=port_a, fast_recovery=True)
        assert restarted_port == port_a
        assert (await a.call("tasks/get", {"taskId": second}))["result"]["status"] == "failed"
        await asyncio.sleep(0.2)
        assert effect_path.read_text().splitlines().count("crashed") == 1


@pytest.mark.parametrize("authenticated", [False, True])
async def test_real_session_and_artifact_context(processes, authenticated):
    start, _ = processes
    _, port = await start(authenticated=authenticated)
    principal = {"iss": "issuer", "sub": "alice"} if authenticated else None
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as client:
        rpc = RPC(client, None)
        sessions = set()
        for _ in range(2):
            created = await rpc.call("tools/call", {"name": "artifact"}, principal=principal)
            assert "result" in created, created
            task_id = created["result"]["taskId"]
            result = await rpc.terminal(task_id, principal=principal)
            assert result["status"] == "completed", result
            output = result["result"]
            assert output["content"][0]["text"] == "background artifact", output
            assert output["structuredContent"]["user"] == ("alice" if authenticated else None)
            sessions.add(output["structuredContent"]["session"])
            if authenticated:
                denied = await rpc.call(
                    "tasks/get",
                    {"taskId": task_id},
                    principal={"iss": "issuer", "sub": "bob"},
                )
                assert denied["error"]["code"] == -32602
        assert len(sessions) == 2


async def test_public_sdk_client_extension_and_legacy_fallback(processes):
    start, effect_path = processes
    _, port = await start()
    url = f"http://127.0.0.1:{port}/mcp/"
    async with Client(url, extensions=[TasksPolling()]) as client:
        result = await client.call_tool("effect", {"marker": "modern-sdk", "delay": 0.1})
        assert result.content[0].text == "done"
        assert result.structured_content["session"]
    async with Client(url, mode="legacy") as client:
        result = await client.call_tool("effect", {"marker": "legacy-sdk", "delay": 0})
        assert result.content[0].text == "done"
    assert effect_path.read_text().splitlines() == ["modern-sdk", "legacy-sdk"]
