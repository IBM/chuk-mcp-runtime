"""MCP Apps options for the runtime's native tool and resource decorators."""

import json
from collections.abc import Iterable
from typing import Any

from mcp.server import Server
from mcp.server.apps import (
    APP_MIME_TYPE,
    EXTENSION_ID,
    ResourceCsp,
    ResourcePermissions,
    Visibility,
)
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.types import Resource, Tool
from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.alias_generators import to_camel

__all__ = ["AppTool", "AppResource", "ResourceCsp", "ResourcePermissions"]


def _require_ui_uri(uri: str) -> str:
    if not uri.startswith("ui://"):
        raise ValueError(f"Expected a ui:// resource URI, got {uri!r}")
    return uri


class AppTool(BaseModel):
    """A tool's App resource link, visibility, or both."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    resource_uri: str | None = None
    visibility: list[Visibility] | None = None

    @field_validator("resource_uri")
    @classmethod
    def _validate_resource_uri(cls, uri: str | None) -> str | None:
        return _require_ui_uri(uri) if uri is not None else None


class AppResource(BaseModel):
    """Rendering options to send to the host for an HTML App resource."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    csp: ResourceCsp | None = None
    permissions: ResourcePermissions | None = None
    domain: str | None = None
    prefers_border: bool | None = None


def _registration_meta(
    meta: dict[str, Any] | None, app: AppTool | AppResource | None
) -> dict[str, Any] | None:
    if meta is not None and not isinstance(meta, dict):
        raise TypeError("meta must be a JSON object")
    if app is not None:
        if meta is not None and ("ui" in meta or "ui/resourceUri" in meta):
            raise ValueError("Use app= or raw UI metadata, not both")
        meta = {**(meta or {}), "ui": app.model_dump(mode="json", by_alias=True, exclude_none=True)}
    if meta is None:
        return None
    if "ui" in meta and not isinstance(meta["ui"], dict):
        raise ValueError("UI metadata must be a JSON object")
    # Snapshot author-supplied metadata and reject unsupported values at declaration.
    try:
        return json.loads(json.dumps(meta, allow_nan=False))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("meta must contain JSON-serializable values") from exc


def _tool_registration_meta(
    meta: dict[str, Any] | None, app: AppTool | None
) -> dict[str, Any] | None:
    meta = _registration_meta(meta, app)
    if meta is None:
        return None
    if "ui/resourceUri" in meta:
        ui = meta.setdefault("ui", {})
        if ui.setdefault("resourceUri", meta["ui/resourceUri"]) != meta["ui/resourceUri"]:
            raise ValueError("Conflicting App resource URIs in tool metadata")
    ui = meta.get("ui")
    if ui is not None:
        # Validate standard fields and preserve any extra raw metadata for the host.
        AppTool.model_validate({key: ui[key] for key in ("resourceUri", "visibility") if key in ui})
        if "resourceUri" in ui and ui["resourceUri"] is None:
            raise ValueError("UI resourceUri must be a ui:// resource URI")
        if "visibility" in ui and ui["visibility"] is None:
            raise ValueError("UI visibility must be an array")
    return meta


async def _advertise_apps_on_initialize(
    ctx: ServerRequestContext[Any, Any], call_next: CallNext
) -> HandlerResult:
    result = await call_next(ctx)
    if ctx.method == "initialize" and isinstance(result, dict):
        # MCP SDK 2.3 drops extensions from the legacy wire schema. Middleware
        # receives the serialized response; restore only Apps, which works on legacy.
        capabilities = result.get("capabilities")
        if isinstance(capabilities, dict):
            capabilities.setdefault("extensions", {}).setdefault(EXTENSION_ID, {})
    return result


def _register_apps(server: Server, tools: Iterable[Tool], resources: Iterable[Resource]) -> None:
    """Check links after registration, then advertise the extension when in use."""
    app_uris = {resource.uri for resource in resources if resource.mime_type == APP_MIME_TYPE}
    for tool in tools:
        meta = getattr(tool, "meta", None)
        if not meta:
            continue
        ui = meta.get("ui")
        if isinstance(ui, dict) and "resourceUri" in ui:
            uri = ui["resourceUri"]
            if not isinstance(uri, str) or uri not in app_uris:
                raise ValueError(
                    f"Tool {tool.name!r} links to {uri!r}; "
                    f"register that ui:// resource with MIME type {APP_MIME_TYPE!r}"
                )
    if app_uris:
        server.extensions[EXTENSION_ID] = {}
        server.middleware.append(_advertise_apps_on_initialize)
