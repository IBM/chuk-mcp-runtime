"""Keep per-request envelopes out of the SDK's legacy HTTP dispatcher."""

import json

from mcp.server._streamable_http_modern import handle_modern_request
from mcp.server.streamable_http_manager import (
    StreamableHTTPSessionManager as SDKSessionManager,
)
from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
)
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.types import Message, Receive, Scope, Send


class StreamableHTTPSessionManager(SDKSessionManager):
    """Classify per-request envelopes before trusting a legacy version header.

    SDK 2.3.0 selects the dispatcher from the HTTP header alone (its L49 TODO).
    Reuse its modern entry point so all header, envelope and security checks run
    against the original request. The inherited body-limit middleware runs first.

    Remove this adapter when the SDK provides body-aware era classification.
    https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http#server-validation
    """

    async def _handle_request(self, scope: Scope, receive: Receive, send: Send) -> None:
        header = Headers(scope=scope).get(MCP_PROTOCOL_VERSION_HEADER)
        if scope.get("method") != "POST" or (
            header is not None and header not in HANDSHAKE_PROTOCOL_VERSIONS
        ):
            await super()._handle_request(scope, receive, send)
            return

        try:
            body = await Request(scope, receive).body()
        except ClientDisconnect:
            return
        try:
            decoded = json.loads(body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            decoded = None  # Leave parse errors to the SDK's existing response path.

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        params = decoded.get("params") if isinstance(decoded, dict) else None
        meta = params.get("_meta") if isinstance(params, dict) else None
        if (
            isinstance(decoded, dict)
            and "id" in decoded
            and isinstance(meta, dict)
            and any(
                key in meta
                for key in (
                    PROTOCOL_VERSION_META_KEY,
                    CLIENT_CAPABILITIES_META_KEY,
                    CLIENT_INFO_META_KEY,
                )
            )
        ):
            await handle_modern_request(
                self.app,
                self.security_settings,
                self.json_response,
                self._lifespan_state,
                scope,
                replay,
                send,
            )
            return

        await super()._handle_request(scope, replay, send)
