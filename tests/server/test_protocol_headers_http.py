"""Protocol headers validated through the runtime's real HTTP application."""

import contextlib
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server import Server as RealServer
from mcp_types.jsonrpc import HEADER_MISMATCH

import chuk_mcp_runtime.server.server as server_module
from chuk_mcp_runtime.common.mcp_tool_decorator import (
    TOOLS_REGISTRY,
    initialize_tool_registry,
    mcp_tool,
)

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
BODY_LIMIT = 32768
pytestmark = pytest.mark.asyncio


def envelope(method="server/discover", version=MODERN, request_id=1):
    params = {
        "_meta": {
            VERSION_KEY: version,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    }
    if method == "tools/call":
        params.update(name="header_probe", arguments={"text": "hello"})
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def routing_headers(method="server/discover", version=MODERN):
    headers = {"Mcp-Method": method}
    if version is not None:
        headers["MCP-Protocol-Version"] = version
    if method == "tools/call":
        headers["Mcp-Name"] = "header_probe"
    return headers


@pytest.fixture(params=[True, False], ids=["stateless", "stateful"])
def endpoint(request, monkeypatch, clear_tools_registry):
    apps = []
    calls = []

    class CaptureServer:
        def __init__(self, config):
            apps.append(config.app)

        async def serve(self):
            return None

    monkeypatch.setattr(server_module.uvicorn, "Server", CaptureServer)

    @mcp_tool(name="header_probe")
    async def probe(text: str) -> str:
        calls.append(text)
        return text

    @mcp_tool(name="numeric_probe")
    async def numeric_probe(value: int) -> str:
        calls.append(value)
        return str(value)

    runtime = server_module.MCPServer(
        {
            "server": {"type": "streamable-http"},
            "streamable-http": {
                "stateless": request.param,
                "json_response": True,
                "max_request_body_size": BODY_LIMIT,
            },
            "artifacts": {"enabled": False},
            "tasks": {"enabled": False},
        },
        tools_registry=TOOLS_REGISTRY,
    )

    @contextlib.asynccontextmanager
    async def create():
        await initialize_tool_registry()
        TOOLS_REGISTRY["numeric_probe"]._mcp_tool.input_schema["properties"]["value"][
            "x-mcp-header"
        ] = "Quantity"
        runtime._setup_artifact_store = AsyncMock()
        await runtime.serve()
        app = apps[-1]
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="http://runtime",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client:
                yield client, calls

    return create


async def initialize_legacy(client):
    response = await client.post(
        "/mcp/",
        json={
            "jsonrpc": "2.0",
            "id": "initialize",
            "method": "initialize",
            "params": {
                "protocolVersion": LEGACY,
                "capabilities": {},
                "clientInfo": {"name": "header-tests", "version": "1"},
            },
        },
        headers={"MCP-Protocol-Version": LEGACY},
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["protocolVersion"] == LEGACY
    session_id = response.headers.get("Mcp-Session-Id")
    headers = {"Mcp-Session-Id": session_id} if session_id else {}
    initialized = await client.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={**headers, "MCP-Protocol-Version": LEGACY},
    )
    assert initialized.status_code == 202, initialized.text
    return headers


async def test_empty_resource_templates_include_cache_hints(endpoint):
    async with endpoint() as (client, calls):
        method = "resources/templates/list"
        response = await client.post(
            "/mcp/", json=envelope(method), headers=routing_headers(method)
        )
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert {
            key: result[key] for key in ("resultType", "resourceTemplates", "ttlMs", "cacheScope")
        } == {
            "resultType": "complete",
            "resourceTemplates": [],
            "ttlMs": 0,
            "cacheScope": "private",
        }
        assert result.get("nextCursor") is None
        assert calls == []


async def test_empty_resource_templates_keep_legacy_wire_shape(endpoint):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        response = await client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "resources/templates/list"},
            headers={**session, "MCP-Protocol-Version": LEGACY},
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"] == {"resourceTemplates": []}
        assert calls == []


@pytest.mark.parametrize("method", ["server/discover", "tools/call", "unknown/method"])
@pytest.mark.parametrize("header,body", [(LEGACY, MODERN), (MODERN, LEGACY), (None, MODERN)])
async def test_version_mismatch_is_rejected_before_dispatch(endpoint, method, header, body):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        response = await client.post(
            "/mcp/",
            json=envelope(method, body, request_id="mismatch"),
            headers={**session, **routing_headers(method, header)},
        )
        assert response.status_code == 400, response.text
        reply = response.json()
        assert reply["id"] == "mismatch"
        assert reply["error"]["code"] == HEADER_MISMATCH
        assert calls == []


async def test_valid_modern_discovery_and_call(endpoint):
    async with endpoint() as (client, calls):
        discovered = await client.post("/mcp/", json=envelope(), headers=routing_headers())
        assert discovered.status_code == 200, discovered.text
        assert MODERN in discovered.json()["result"]["supportedVersions"]
        response = await client.post(
            "/mcp/", json=envelope("tools/call"), headers=routing_headers("tools/call")
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["content"][0]["text"] == "hello"
        assert calls == ["hello"]


async def test_valid_legacy_initialize_list_and_call(endpoint):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        headers = {**session, "MCP-Protocol-Version": LEGACY}
        listed = await client.post(
            "/mcp/", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers
        )
        assert listed.status_code == 200, listed.text
        assert "header_probe" in {tool["name"] for tool in listed.json()["result"]["tools"]}
        response = await client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "header_probe", "arguments": {"text": "legacy"}},
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["content"][0]["text"] == "legacy"
        assert calls == ["legacy"]


@pytest.mark.parametrize("version", [LEGACY, MODERN])
async def test_malformed_json_stays_a_parse_error(endpoint, version):
    async with endpoint() as (client, calls):
        response = await client.post(
            "/mcp/",
            content=b"{",
            headers={**routing_headers(version=version), "Content-Type": "application/json"},
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == -32700
        assert calls == []


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
@pytest.mark.parametrize("version", [LEGACY, MODERN])
async def test_body_size_limit_precedes_protocol_validation(endpoint, version, chunked):
    async with endpoint() as (client, calls):
        body = envelope("tools/call")
        body["params"]["arguments"]["text"] = "x" * BODY_LIMIT
        raw = json.dumps(body).encode()

        async def chunks():
            for start in range(0, len(raw), 100):
                yield raw[start : start + 100]

        response = await client.post(
            "/mcp/",
            content=chunks() if chunked else raw,
            headers={**routing_headers("tools/call", version), "Content-Type": "application/json"},
        )
        assert response.status_code == 413, response.text
        assert calls == []


async def test_duplicate_version_header_cannot_select_legacy_dispatch(endpoint):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        response = await client.post(
            "/mcp/",
            json=envelope("tools/call"),
            headers=[
                *session.items(),
                ("MCP-Protocol-Version", LEGACY),
                ("MCP-Protocol-Version", MODERN),
                ("Mcp-Method", "tools/call"),
                ("Mcp-Name", "header_probe"),
            ],
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == HEADER_MISMATCH
        assert calls == []


@pytest.mark.parametrize("version", [LEGACY, None])
async def test_modern_envelope_is_validated_before_a_legacy_session_is_required(endpoint, version):
    async with endpoint() as (client, calls):
        response = await client.post(
            "/mcp/", json=envelope(), headers=routing_headers(version=version)
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == HEADER_MISMATCH
        assert calls == []


async def test_small_chunked_legacy_request_is_replayed_intact(endpoint):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        raw = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "header_probe", "arguments": {"text": "chunked"}},
            }
        ).encode()

        async def chunks():
            for start in range(0, len(raw), 10):
                yield raw[start : start + 10]

        response = await client.post(
            "/mcp/",
            content=chunks(),
            headers={**session, "MCP-Protocol-Version": LEGACY, "Content-Type": "application/json"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["content"][0]["text"] == "chunked"
        assert calls == ["chunked"]


@pytest.mark.parametrize("header,body", [(LEGACY, "2025-06-18"), ("2025-06-18", LEGACY)])
async def test_per_request_version_mismatch_is_not_dispatched_as_legacy(endpoint, header, body):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        response = await client.post(
            "/mcp/",
            json=envelope("tools/call", body),
            headers={**session, **routing_headers("tools/call", header)},
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == HEADER_MISMATCH
        assert calls == []


@pytest.mark.parametrize("header,value", [("Mcp-Method", "tools/list"), ("Mcp-Name", "other_tool")])
async def test_other_mirrored_header_mismatches_are_rejected_before_call(endpoint, header, value):
    async with endpoint() as (client, calls):
        response = await client.post(
            "/mcp/",
            json=envelope("tools/call"),
            headers={**routing_headers("tools/call"), header: value},
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == HEADER_MISMATCH
        assert calls == []


@pytest.mark.parametrize("version", [{"invalid": "version"}, [MODERN], None])
async def test_malformed_version_values_do_not_escape_header_validation(endpoint, version):
    async with endpoint() as (client, calls):
        response = await client.post(
            "/mcp/",
            json=envelope("tools/call", version),
            headers=routing_headers("tools/call", LEGACY),
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == HEADER_MISMATCH
        assert calls == []


async def test_missing_capabilities_preserves_sdk_envelope_error(endpoint):
    async with endpoint() as (client, calls):
        body = envelope()
        del body["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
        response = await client.post("/mcp/", json=body, headers=routing_headers(version=LEGACY))
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == -32602
        assert calls == []


async def test_matching_unsupported_version_preserves_sdk_negotiation_error(endpoint):
    async with endpoint() as (client, calls):
        unsupported = "2099-01-01"
        response = await client.post(
            "/mcp/",
            json=envelope(version=unsupported),
            headers=routing_headers(version=unsupported),
        )
        assert response.status_code == 400, response.text
        error = response.json()["error"]
        assert error["code"] == -32022
        assert error["data"]["requested"] == unsupported
        assert MODERN in error["data"]["supported"]
        assert calls == []


@pytest.mark.parametrize("request_id", [{"invalid": "id"}, [1]])
async def test_malformed_request_id_preserves_sdk_invalid_request_error(endpoint, request_id):
    async with endpoint() as (client, calls):
        response = await client.post(
            "/mcp/", json=envelope(request_id=request_id), headers=routing_headers(version=LEGACY)
        )
        assert response.status_code == 400, response.text
        reply = response.json()
        assert reply["id"] is None
        assert reply["error"]["code"] == -32600
        assert calls == []


@pytest.mark.parametrize("version", [LEGACY, None, MODERN])
async def test_deeply_nested_json_remains_a_parse_error(endpoint, version):
    async with endpoint() as (client, calls):
        raw = b"[" * 10000 + b"0" + b"]" * 10000
        assert len(raw) < BODY_LIMIT
        response = await client.post(
            "/mcp/",
            content=raw,
            headers={**routing_headers(version=version), "Content-Type": "application/json"},
        )
        assert response.status_code == 400, response.text
        reply = response.json()
        assert reply["id"] is None
        assert reply["error"]["code"] == -32700
        assert calls == []


@pytest.mark.parametrize(
    "header_value,body_value,status", [("42", 42.0, 200), ("42.0", 42, 200), ("43", 42, 400)]
)
async def test_integer_parameter_headers_compare_numerically(
    endpoint, header_value, body_value, status
):
    async with endpoint() as (client, calls):
        body = envelope("tools/call")
        body["params"].update(name="numeric_probe", arguments={"value": body_value})
        response = await client.post(
            "/mcp/",
            json=body,
            headers={
                **routing_headers("tools/call"),
                "Mcp-Name": "numeric_probe",
                "Mcp-Param-Quantity": header_value,
            },
        )
        assert response.status_code == status, response.text
        if status == 200:
            assert not response.json()["result"].get("isError")
            assert calls == [body_value]
        else:
            assert response.json()["error"]["code"] == HEADER_MISMATCH
            assert calls == []


@pytest.mark.parametrize("header", [LEGACY, None])
@pytest.mark.parametrize("marker", ["clientCapabilities", "clientInfo"])
async def test_reserved_metadata_without_version_preserves_envelope_error(endpoint, header, marker):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        body = envelope("tools/call")
        body["params"]["_meta"] = {f"io.modelcontextprotocol/{marker}": {}}
        response = await client.post(
            "/mcp/", json=body, headers={**session, **routing_headers("tools/call", header)}
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == -32602
        assert calls == []


async def test_unrelated_application_metadata_remains_a_valid_legacy_call(endpoint):
    async with endpoint() as (client, calls):
        session = await initialize_legacy(client)
        body = envelope("tools/call")
        body["params"]["_meta"] = {"app/example": {"trace": "retained"}}
        response = await client.post(
            "/mcp/", json=body, headers={**session, **routing_headers("tools/call", LEGACY)}
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["content"][0]["text"] == "hello"
        assert calls == ["hello"]


@pytest.mark.parametrize("stateless", [True, False], ids=["stateless", "stateful"])
@pytest.mark.parametrize("version", [LEGACY, None])
async def test_disconnected_body_is_not_dispatched_or_raised(stateless, version):
    manager = server_module.StreamableHTTPSessionManager(
        RealServer("disconnect-test"), stateless=stateless, json_response=True
    )
    headers = [
        (b"host", b"localhost"),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
    ]
    if version is not None:
        headers.append((b"mcp-protocol-version", version.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "scheme": "http",
        "method": "POST",
        "path": "/mcp/",
        "raw_path": b"/mcp/",
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 1234),
    }
    messages = iter(
        [
            {
                "type": "http.request",
                "body": b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":',
                "more_body": True,
            },
            {"type": "http.disconnect"},
        ]
    )
    sent = []

    async def receive():
        return next(messages, {"type": "http.disconnect"})

    async def send(message):
        sent.append(message)

    async with manager.run():
        await manager.handle_request(scope, receive, send)
    assert sent == []
