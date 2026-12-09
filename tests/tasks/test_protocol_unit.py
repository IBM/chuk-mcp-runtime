"""Handler registration and request validation without a server or Redis."""

from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import MCPError
from mcp_types.jsonrpc import HEADER_MISMATCH

from chuk_mcp_runtime.tasks import TASKS_EXTENSION
from chuk_mcp_runtime.tasks.context import caller_identity, set_verified_claims
from chuk_mcp_runtime.tasks.errors import TaskError, TaskNotFoundError
from chuk_mcp_runtime.tasks.models import TaskParams, UpdateTaskParams
from chuk_mcp_runtime.tasks.protocol import (
    capable,
    protocol_error,
    register_tasks,
    require_task_request,
)
from chuk_mcp_runtime.tasks.service import TaskService

from .fakes import FakeTaskStore

MODERN = "2026-07-28"
CAPABILITIES = {"io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}}}


def ctx(task_id="t1", *, version=MODERN, meta=CAPABILITIES, header="t1", method=None, params=None):
    headers = {} if header is None else {"mcp-name": header}
    return SimpleNamespace(
        protocol_version=version,
        meta=meta,
        request=SimpleNamespace(headers=headers),
        request_id=1,
        method=method,
        params=params,
    )


class Meta:
    def __init__(self, data):
        self.data = data

    def model_dump(self, **kwargs):
        return self.data


def code(exc):
    return exc.value.code


def test_capable_requires_modern_protocol_and_tasks_extension():
    assert capable(ctx())
    assert capable(ctx(meta=Meta(CAPABILITIES)))
    assert not capable(ctx(version="2025-06-18"))
    assert not capable(ctx(meta=None))
    assert not capable(ctx(meta={}))
    key = "io.modelcontextprotocol/clientCapabilities"
    assert not capable(ctx(meta={key: "nope"}))
    assert not capable(ctx(meta={key: {"extensions": []}}))
    assert not capable(ctx(meta={key: {"extensions": {TASKS_EXTENSION: "x"}}}))


def test_require_task_request_validates_protocol_capability_and_name_header():
    require_task_request(ctx(), "t1")
    with pytest.raises(MCPError) as exc:
        require_task_request(ctx(version="2025-06-18"), "t1")
    assert code(exc) == -32601
    with pytest.raises(MCPError) as exc:
        require_task_request(ctx(meta={}), "t1")
    assert code(exc) == -32021
    assert exc.value.data == {"requiredCapabilities": {"extensions": {TASKS_EXTENSION: {}}}}
    with pytest.raises(MCPError) as exc:
        require_task_request(ctx(header=None), "t1")
    assert code(exc) == HEADER_MISMATCH
    with pytest.raises(MCPError) as exc:
        require_task_request(ctx(header="other"), "t1")
    assert code(exc) == HEADER_MISMATCH
    no_headers = SimpleNamespace(
        protocol_version=MODERN, meta=CAPABILITIES, request=SimpleNamespace(headers=None)
    )
    with pytest.raises(MCPError):
        require_task_request(no_headers, "t1")


def test_protocol_error_exposes_reason_only():
    error = protocol_error(TaskError("why", "message"))
    assert (error.code, error.message, error.data) == (-32000, "message", {"reason": "why"})


class Server:
    def __init__(self):
        self.extensions = {}
        self.middleware = []
        self.handlers = {}

    def add_request_handler(self, method, model, handler):
        self.handlers[method] = (model, handler)


@pytest.fixture
def wired(fast_config):
    store = FakeTaskStore()
    service = TaskService(store, fast_config)
    server = Server()
    register_tasks(server, service)
    return server, service, store


@pytest.fixture
def identity():
    def as_user(sub):
        set_verified_claims({"sub": sub, "iss": "i"})

    yield as_user
    set_verified_claims(None)


def test_registration_declares_extension_and_handlers(wired):
    server, _, _ = wired
    assert server.extensions == {TASKS_EXTENSION: {}}
    assert {m: model for m, (model, _) in server.handlers.items()} == {
        "tasks/get": TaskParams,
        "tasks/cancel": TaskParams,
        "tasks/update": UpdateTaskParams,
    }
    assert len(server.middleware) == 1


@pytest.mark.asyncio
async def test_get_cancel_and_update_round_trip(wired):
    server, _, store = wired
    await store.create("t1", "tok", "", 5)
    params = TaskParams.model_validate({"taskId": "t1"})
    got = await server.handlers["tasks/get"][1](ctx(), params)
    assert got.status == "working" and got.task_id == "t1"
    assert await server.handlers["tasks/cancel"][1](ctx(), params) == {"resultType": "complete"}
    assert store.records["t1"]["cancel_requested"] == "1"
    update = UpdateTaskParams.model_validate({"taskId": "t1", "inputResponses": {"stale": 1}})
    assert await server.handlers["tasks/update"][1](ctx(), update) == {"resultType": "complete"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["tasks/get", "tasks/cancel", "tasks/update"])
async def test_handlers_translate_task_errors_and_validate_requests(wired, method):
    server, _, _ = wired
    handler = server.handlers[method][1]
    body = {"taskId": "missing", "inputResponses": {}}
    params = server.handlers[method][0].model_validate(body)
    with pytest.raises(MCPError) as exc:
        await handler(ctx(header="missing"), params)
    assert exc.value.code == TaskNotFoundError.code
    assert exc.value.data == {"reason": "not_found"}
    with pytest.raises(MCPError) as exc:
        await handler(ctx(header="mismatch"), params)
    assert exc.value.code == HEADER_MISMATCH


@pytest.mark.asyncio
async def test_handlers_scope_tasks_to_their_owner(wired, identity):
    server, _, store = wired
    identity("alice")
    owner, _ = caller_identity()
    await store.create("t1", "tok", owner, 5)
    params = TaskParams.model_validate({"taskId": "t1"})
    assert (await server.handlers["tasks/get"][1](ctx(), params)).task_id == "t1"
    identity("mallory")
    with pytest.raises(MCPError) as exc:
        await server.handlers["tasks/get"][1](ctx(), params)
    assert exc.value.data == {"reason": "not_found"}
    identity("")  # An empty subject is an identity error, not an anonymous caller.
    with pytest.raises(MCPError) as exc:
        await server.handlers["tasks/cancel"][1](ctx(), params)
    assert exc.value.data == {"reason": "identity"}


@pytest.mark.asyncio
async def test_subscription_middleware_requires_capability_only_for_task_ids(wired):
    server, _, _ = wired
    middleware = server.middleware[0]
    seen = []

    async def call_next(context):
        seen.append(context)
        return "next"

    def listen(params, **kwargs):
        return ctx(method="subscriptions/listen", params=params, **kwargs)

    assert await middleware(listen({"notifications": {"taskIds": ["a"]}}), call_next) == "next"
    assert await middleware(listen({"notifications": {"toolsChanged": True}}, meta={}), call_next)
    assert await middleware(listen(None, meta={}), call_next) == "next"
    assert await middleware(listen({"notifications": []}, meta={}), call_next) == "next"
    other = ctx(method="tools/list", params={"notifications": {"taskIds": []}}, meta={})
    assert await middleware(other, call_next) == "next"
    legacy = listen({"notifications": {"taskIds": []}}, version="2025-06-18", meta={})
    assert await middleware(legacy, call_next) == "next"
    with pytest.raises(MCPError) as exc:
        await middleware(listen({"notifications": {"taskIds": ["a"]}}, meta={}), call_next)
    assert exc.value.code == -32021
    assert len(seen) == 6
