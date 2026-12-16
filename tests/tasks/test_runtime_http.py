"""Real SDK HTTP dispatch plus Redis; no serializer or task-store mocks."""

import asyncio
import contextlib
import itertools
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jsonschema
import jwt
import pytest
import pytest_asyncio
from mcp.types import CallToolResult, TextContent
from mcp_types.jsonrpc import HEADER_MISMATCH

import chuk_mcp_runtime.server.server as server_module
from chuk_mcp_runtime import AppResource, AppTool, mcp_resource
from chuk_mcp_runtime.common import mcp_resource_decorator
from chuk_mcp_runtime.common import verify_credentials as credentials
from chuk_mcp_runtime.common.mcp_tool_decorator import TOOLS_REGISTRY, mcp_tool
from chuk_mcp_runtime.server.request_context import get_request_headers, send_progress
from chuk_mcp_runtime.session import native_session_management as sessions
from chuk_mcp_runtime.tasks import TASKS_EXTENSION

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


class MemorySessions:
    """Exercise the actual runtime context pipeline with deterministic metadata."""

    def __init__(self):
        self.records = {}
        self._current_session = None

    async def create_session(self, user_id=None, **kwargs):
        session_id = uuid.uuid4().hex
        self.records[session_id] = SimpleNamespace(
            user_id=user_id,
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
        )
        return session_id

    async def get_session_metadata(self, session_id):
        return self.records[session_id]

    async def validate_session(self, session_id):
        return session_id in self.records

    def get_current_session(self):
        return sessions.get_session_or_none()

    def get_current_user(self):
        return sessions.get_user_or_none()

    def set_current_session(self, session_id, user_id=None):
        sessions._session_ctx.set(session_id)
        sessions.set_user_context(user_id)

    async def auto_create_session_if_needed(self, user_id=None):
        current = self.get_current_session()
        if not current:
            current = await self.create_session(user_id)
        self.set_current_session(current, user_id)
        return current

    async def extend_session(self, session_id):
        return session_id in self.records


class RPC:
    def __init__(self, client, runtime):
        self.client = client
        self.runtime = runtime
        self.ids = itertools.count(1)

    async def call(
        self, method, params=None, *, capable=True, principal=None, route=None, extra_headers=None
    ):
        params = dict(params or {})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {
                "extensions": {TASKS_EXTENSION: {}} if capable else {}
            },
        }
        headers = {
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": method,
            "Accept": "application/json, text/event-stream",
        }
        name = params.get("name") or params.get("taskId") or params.get("uri")
        if name:
            headers["Mcp-Name"] = route if route is not None else name
        if principal is not None:
            claims = {"exp": time.time() + 60, **principal}
            headers["Authorization"] = "Bearer " + jwt.encode(
                claims, credentials.JWT_SECRET_KEY, algorithm=credentials.JWT_ALGORITHM
            )
        headers.update(extra_headers or {})
        response = await self.client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params},
            headers=headers,
        )
        return response.json()

    async def terminal(self, task_id, **kwargs):
        async with asyncio.timeout(4):
            while True:
                reply = await self.call("tasks/get", {"taskId": task_id}, **kwargs)
                assert "result" in reply, reply
                result = reply["result"]
                if result["status"] != "working":
                    return result
                await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def rpc_factory(monkeypatch, clear_tools_registry):
    url = os.getenv("CHUK_TASKS_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set CHUK_TASKS_TEST_REDIS_URL for HTTP/Redis acceptance")
    apps = []

    class CaptureServer:
        def __init__(self, config):
            apps.append(config.app)

        async def serve(self):
            return None

    monkeypatch.setattr(server_module.uvicorn, "Server", CaptureServer)

    @mcp_tool(task=True)
    async def typed(delay: float = 0.0) -> CallToolResult:
        await asyncio.sleep(delay)
        await send_progress(1, 1, "finished")
        return CallToolResult(
            content=[TextContent(type="text", text="hello")],
            structured_content={
                "user": sessions.get_user_or_none(),
                "session": sessions.require_session(),
                "header": (get_request_headers() or {}).get("x-app"),
            },
            meta={"app/example": "kept"},
        )

    @mcp_tool()
    async def inline() -> str:
        return "inline"

    @mcp_tool(task=True)
    async def chunks():
        yield "first"
        yield {"delta": "second"}

    @mcp_tool(task=True, timeout=0.3)
    async def stalled():
        yield "first"
        await asyncio.sleep(60)

    @mcp_tool(task=True)
    async def unserializable():
        return object()

    @mcp_tool(task=True)
    async def exception() -> str:
        raise ValueError("tool failed")

    @mcp_tool(task=True)
    async def explicit_session(session_id: str) -> str:
        return sessions.require_session()

    @mcp_tool(task=True)
    async def interaction() -> str:
        from chuk_mcp_runtime.server.request_context import get_request_context

        return await get_request_context().session.send_request("not-supported")

    @mcp_tool(name="application.needs_value", task=True)
    async def needs_value(value: int) -> str:
        return str(value)

    @contextlib.asynccontextmanager
    async def create(
        *, authenticated=False, enabled=True, overrides=None, copy_registry=False, redis_url=url
    ):
        config = {
            "host": {"name": "http-" + uuid.uuid4().hex},
            "server": {"type": "streamable-http", "auth": "bearer" if authenticated else None},
            "artifacts": {"enabled": False, "storage_provider": "memory"},
            "sessions": {"sandbox_id": "http-task-tests"},
            "tools": {"timeout": 3},
            "tasks": {
                "enabled": enabled,
                "heartbeat_seconds": 0.1,
                "lease_seconds": 5,
                "redis_timeout_seconds": 1,
                "reaper_seconds": 0.1,
                "shutdown_grace_seconds": 0,
                "max_creations_per_second": 1000,
                **(overrides or {}),
            },
        }
        runtime = server_module.MCPServer(
            config, tools_registry=dict(TOOLS_REGISTRY) if copy_registry else None
        )
        runtime.session_manager = MemorySessions()
        runtime._setup_artifact_store = AsyncMock()
        with monkeypatch.context() as env:
            env.setenv("TASKS_REDIS_URL", redis_url)
            await runtime.serve()
        app = apps[-1]
        try:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app), base_url="http://runtime"
                ) as client:
                    yield RPC(client, runtime)
        finally:
            if runtime.task_service and redis_url == url:
                store = runtime.task_service.store
                keys = [k async for k in store.redis.scan_iter(match=store.prefix + ":*")]
                if keys:
                    await store.redis.delete(*keys)
                await store.close()

    yield create


async def test_native_wire_task_result_and_schema(rpc_factory):
    schema = json.loads((Path(__file__).parent / "fixtures/tasks-2026-07-28.json").read_text())
    async with rpc_factory() as rpc:
        discover = await rpc.call("server/discover")
        assert TASKS_EXTENSION in discover["result"]["capabilities"]["extensions"]
        created = await rpc.call("tools/call", {"name": "typed", "arguments": {}})
        assert "result" in created, created
        handle = created["result"]
        assert handle["resultType"] == "task"
        assert len(handle["taskId"]) >= 43
        result = await rpc.terminal(handle["taskId"])
        assert result["result"]["content"][0]["text"] == "hello"
        assert result["result"]["_meta"]["app/example"] == "kept"
        assert result["result"]["structuredContent"]["session"]
        assert result["statusMessage"] == "finished"
        for name, data in [("CreateTaskResult", handle), ("GetTaskResult", result)]:
            jsonschema.validate(data, {"$ref": f"#/$defs/{name}", "$defs": schema["$defs"]})


async def test_app_tool_preserves_metadata_and_result_with_tasks(rpc_factory, monkeypatch):
    uri = "ui://tasks/preview.html"
    html = "<!doctype html><html lang='en'><title>Task preview</title><p>Ready</p></html>"
    app_extension = "io.modelcontextprotocol/ui"
    monkeypatch.setattr(mcp_resource_decorator, "RESOURCES_REGISTRY", {})

    @mcp_resource(uri, "Task preview", app=AppResource(prefers_border=False))
    def preview() -> str:
        return html

    @mcp_tool(task=True, app=AppTool(resource_uri=uri))
    async def preview_task() -> CallToolResult:
        return CallToolResult(
            content=[TextContent(type="text", text="Ready")],
            structured_content={"ready": True},
            _meta={"example": "preview"},
        )

    principal = {"iss": "issuer", "sub": "app-viewer"}
    async with rpc_factory(copy_registry=True, authenticated=True) as rpc:
        denied = await rpc.call("resources/read", {"uri": uri})
        assert denied == {"error": "Not authenticated"}
        denied = await rpc.call("tools/call", {"name": "preview_task"})
        assert denied == {"error": "Not authenticated"}

        discover = await rpc.call("server/discover", principal=principal)
        assert {TASKS_EXTENSION, app_extension} <= discover["result"]["capabilities"][
            "extensions"
        ].keys()
        listing = await rpc.call("tools/list", principal=principal)
        tool = next(tool for tool in listing["result"]["tools"] if tool["name"] == "preview_task")
        assert tool["_meta"]["ui"]["resourceUri"] == uri
        page = (await rpc.call("resources/read", {"uri": uri}, principal=principal))["result"][
            "contents"
        ][0]
        assert page["mimeType"] == "text/html;profile=mcp-app"
        assert page["_meta"]["ui"] == {"prefersBorder": False}
        assert page["text"] == html

        created = await rpc.call("tools/call", {"name": "preview_task"}, principal=principal)
        assert created["result"]["resultType"] == "task"
        completed = await rpc.terminal(created["result"]["taskId"], principal=principal)
        inline = await rpc.call(
            "tools/call", {"name": "preview_task"}, capable=False, principal=principal
        )
        for result in (completed["result"], inline["result"]):
            assert result["resultType"] == "complete"
            assert result["content"][0]["text"] == "Ready"
            assert result["structuredContent"] == {"ready": True}
            assert result["_meta"]["example"] == "preview"


async def test_no_capability_and_unmarked_tools_remain_inline(rpc_factory):
    async with rpc_factory() as rpc:
        for name, capability in [("typed", False), ("inline", True)]:
            reply = await rpc.call("tools/call", {"name": name}, capable=capability)
            assert reply["result"]["resultType"] == "complete"
            assert reply["result"]["content"][0]["text"] in {"hello", "inline"}
        reply = await rpc.call("tools/call", {"name": "typed", "arguments": {"delay": "invalid"}})
        assert reply["result"]["isError"] is True
        assert "taskId" not in reply["result"]


async def test_capabilities_routing_and_update_noop(rpc_factory):
    async with rpc_factory() as rpc:
        created = await rpc.call("tools/call", {"name": "typed", "arguments": {"delay": 0.2}})
        task_id = created["result"]["taskId"]
        absent = await rpc.call("tasks/get", {"taskId": task_id}, capable=False)
        assert absent["error"]["code"] == -32021
        mismatch = await rpc.call("tasks/get", {"taskId": task_id}, route="wrong")
        assert mismatch["error"]["code"] == HEADER_MISMATCH
        unknown = await rpc.call("tasks/get", {"taskId": "unknown"})
        assert unknown["error"]["code"] == -32602
        updated = await rpc.call(
            "tasks/update", {"taskId": task_id, "inputResponses": {"never-issued": {"value": 1}}}
        )
        assert updated["result"]["resultType"] == "complete"
        assert (await rpc.terminal(task_id))["status"] == "completed"


@pytest.mark.parametrize("task_ids", [["unknown-task"], []])
async def test_task_notifications_require_declared_tasks_capability(rpc_factory, task_ids):
    async with rpc_factory() as rpc:
        reply = await rpc.call(
            "subscriptions/listen", {"notifications": {"taskIds": task_ids}}, capable=False
        )
        assert reply["error"]["code"] == -32021
        assert reply["error"]["data"]["requiredCapabilities"] == {
            "extensions": {TASKS_EXTENSION: {}}
        }


@pytest.mark.parametrize(
    "enabled,capability,notifications",
    [
        (True, True, {"taskIds": ["unknown-task"]}),
        (True, False, {}),
        (True, False, {"toolsListChanged": True}),
        (False, False, {"taskIds": ["unknown-task"]}),
    ],
)
async def test_unsupported_subscriptions_remain_unadvertised(
    rpc_factory, enabled, capability, notifications
):
    async with rpc_factory(enabled=enabled) as rpc:
        reply = await rpc.call(
            "subscriptions/listen", {"notifications": notifications}, capable=capability
        )
        assert reply["error"]["code"] == -32601
        discover = await rpc.call("server/discover")
        capabilities = discover["result"]["capabilities"]
        assert capabilities["tools"]["listChanged"] is False
        assert capabilities["resources"]["listChanged"] is False
        assert capabilities["resources"]["subscribe"] is False


@pytest.mark.parametrize("include_responses", [False, True])
async def test_update_requires_explicit_input_responses(rpc_factory, include_responses):
    async with rpc_factory() as rpc:
        created = await rpc.call("tools/call", {"name": "typed"})
        task_id = created["result"]["taskId"]
        params = {"taskId": task_id}
        if include_responses:
            params["inputResponses"] = {}
        reply = await rpc.call("tasks/update", params)
        if include_responses:
            assert reply["result"]["resultType"] == "complete"
        else:
            assert reply["error"]["code"] == -32602
        assert (await rpc.terminal(task_id))["status"] == "completed"


async def test_authenticated_ownership_and_no_subject_downgrade(rpc_factory):
    alice = {"iss": "issuer", "sub": "alice"}
    async with rpc_factory(authenticated=True) as rpc:
        created = await rpc.call("tools/call", {"name": "typed"}, principal=alice)
        assert "result" in created, created
        task_id = created["result"]["taskId"]
        for other in [{"iss": "issuer", "sub": "bob"}, {"iss": "other", "sub": "alice"}]:
            denied = await rpc.call("tasks/get", {"taskId": task_id}, principal=other)
            assert denied["error"]["code"] == -32602
        result = await rpc.terminal(task_id, principal=alice)
        assert result["result"]["structuredContent"]["user"] == "alice"
        invalid = await rpc.call("tools/call", {"name": "typed"}, principal={"iss": "issuer"})
        assert invalid["error"]["data"]["reason"] == "identity"


async def test_anonymous_sessions_are_not_reused(rpc_factory):
    async with rpc_factory() as rpc:
        handles = [
            (await rpc.call("tools/call", {"name": "typed"}))["result"]["taskId"] for _ in range(2)
        ]
        results = [await rpc.terminal(handle) for handle in handles]
        sessions_ids = {r["result"]["structuredContent"]["session"] for r in results}
        assert len(sessions_ids) == 2


async def test_generators_and_failure_mapping(rpc_factory):
    async with rpc_factory() as rpc:
        results = {}
        for name in ("chunks", "stalled", "unserializable", "exception"):
            created = await rpc.call("tools/call", {"name": name})
            assert "result" in created, created
            results[name] = await rpc.terminal(created["result"]["taskId"])
        assert [c["text"] for c in results["chunks"]["result"]["content"]] == ["first", "second"]
        assert results["stalled"]["status"] == "completed"
        assert "timed out" in results["stalled"]["result"]["content"][0]["text"]
        assert results["unserializable"]["status"] == "failed"
        assert results["exception"]["status"] == "completed"
        assert "tool failed" in results["exception"]["result"]["content"][0]["text"]


async def test_redis_unavailable_does_not_break_inline(rpc_factory):
    async with rpc_factory(redis_url="redis://127.0.0.1:1/0") as rpc:
        reply = await rpc.call("tools/call", {"name": "typed"}, capable=False)
        assert reply["result"]["content"][0]["text"] == "hello"
        failed = await rpc.call("tools/call", {"name": "typed"})
        assert failed["error"]["data"]["reason"] == "backend_unavailable"


async def test_disabled_feature_does_not_advertise_or_connect(rpc_factory):
    async with rpc_factory(enabled=False, redis_url="redis://127.0.0.1:1/0") as rpc:
        discover = await rpc.call("server/discover")
        assert TASKS_EXTENSION not in discover["result"]["capabilities"].get("extensions", {})
        reply = await rpc.call("tools/call", {"name": "typed"})
        assert reply["result"]["resultType"] == "complete"


async def test_concurrent_principals_and_headers_do_not_leak(rpc_factory):
    async with rpc_factory(authenticated=True) as rpc:

        async def run(user):
            principal = {"iss": "issuer", "sub": user}
            created = await rpc.call(
                "tools/call",
                {"name": "typed", "arguments": {"delay": 0.15}},
                principal=principal,
                extra_headers={"x-app": user + "-header"},
            )
            assert "result" in created, created
            result = await rpc.terminal(created["result"]["taskId"], principal=principal)
            return result["result"]["structuredContent"]

        alice, bob = await asyncio.gather(run("alice"), run("bob"))
        assert (alice["user"], alice["header"]) == ("alice", "alice-header")
        assert (bob["user"], bob["header"]) == ("bob", "bob-header")
        assert alice["session"] != bob["session"]
        denied = await rpc.call(
            "tools/call",
            {"name": "explicit_session", "arguments": {"session_id": alice["session"]}},
            principal={"iss": "issuer", "sub": "bob"},
        )
        assert denied["error"]["data"]["reason"] == "session_owner"


async def test_rejected_admissions_do_not_allocate_sessions(rpc_factory):
    async with rpc_factory(overrides={"max_records": 1}) as rpc:
        created = await rpc.call("tools/call", {"name": "typed"})
        await rpc.terminal(created["result"]["taskId"])
        assert len(rpc.runtime.session_manager.records) == 1
        for _ in range(3):
            denied = await rpc.call("tools/call", {"name": "typed"})
            assert denied["error"]["data"]["reason"] == "storage_capacity"
        assert len(rpc.runtime.session_manager.records) == 1


async def test_detached_client_interactions_fail_explicitly(rpc_factory):
    async with rpc_factory() as rpc:
        created = await rpc.call("tools/call", {"name": "interaction"})
        result = await rpc.terminal(created["result"]["taskId"])
        assert result["status"] == "completed"
        assert "not supported inside background Tasks" in result["result"]["content"][0]["text"]


async def test_copied_lazy_registry_keeps_tool_schema_and_task_policy(rpc_factory):
    async with rpc_factory(copy_registry=True) as rpc:
        listing = await rpc.call("tools/list")
        assert "typed" in {tool["name"] for tool in listing["result"]["tools"]}
        created = await rpc.call("tools/call", {"name": "typed"})
        assert created["result"]["resultType"] == "task"
        assert (await rpc.terminal(created["result"]["taskId"]))["status"] == "completed"


async def test_suffix_alias_validates_arguments_before_task_creation(rpc_factory):
    async with rpc_factory() as rpc:
        invalid = await rpc.call(
            "tools/call", {"name": "needs_value", "arguments": {"value": "not an integer"}}
        )
        assert invalid["result"]["isError"] is True
        assert (
            await rpc.runtime.task_service.store.redis.hlen(
                rpc.runtime.task_service.store.keys()[1]
            )
            == 0
        )


@pytest.mark.parametrize(
    ("settings", "arguments", "reason"),
    [
        ({"max_argument_bytes": 2}, {"delay": 0}, "argument_limit"),
        ({"max_header_bytes": 1}, {}, "header_limit"),
    ],
)
async def test_input_and_context_limits_reject_before_admission(
    rpc_factory, settings, arguments, reason
):
    async with rpc_factory(overrides=settings) as rpc:
        denied = await rpc.call("tools/call", {"name": "typed", "arguments": arguments})
        assert denied["error"]["data"]["reason"] == reason
        assert not rpc.runtime.session_manager.records


async def test_http_drain_preserves_advertisement_and_existing_handles(rpc_factory):
    async with rpc_factory() as rpc:
        created = await rpc.call("tools/call", {"name": "typed", "arguments": {"delay": 0.1}})
        rpc.runtime.config.tasks.accept_new = False
        discover = await rpc.call("server/discover")
        assert TASKS_EXTENSION in discover["result"]["capabilities"]["extensions"]
        rejected = await rpc.call("tools/call", {"name": "typed"})
        assert rejected["error"]["data"]["reason"] == "draining"
        assert (await rpc.terminal(created["result"]["taskId"]))["status"] == "completed"
        inline = await rpc.call("tools/call", {"name": "typed"}, capable=False)
        assert inline["result"]["resultType"] == "complete"
