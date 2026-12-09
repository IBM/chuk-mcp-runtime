"""In-memory context snapshots. No request, token or arguments enter task storage."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from chuk_mcp_runtime.server.request_context import (
    MCPRequestContext,
    get_request_headers,
    set_request_context,
    set_request_headers,
)
from chuk_mcp_runtime.session import native_session_management as sessions
from chuk_mcp_runtime.tasks.errors import TaskError
from chuk_mcp_runtime.types import TasksConfig

_claims: ContextVar[dict[str, Any] | None] = ContextVar("task_verified_claims", default=None)
_background: ContextVar[BackgroundContext | None] = ContextVar("task_background", default=None)


def set_verified_claims(claims: dict[str, Any] | None):
    return _claims.set(claims)


def reset_verified_claims(token: Any) -> None:
    _claims.reset(token)


def caller_identity() -> tuple[str, str | None]:
    claims = _claims.get()
    if claims is None:
        return "", None
    subject = next((claims.get(k) for k in ("sub", "user_id", "uid", "id") if claims.get(k)), None)
    if not isinstance(subject, str) or not subject.strip():
        raise TaskError("identity", "Authenticated Tasks require a stable caller identity")
    principal = json.dumps([claims.get("iss", ""), subject], separators=(",", ":"))
    return hashlib.sha256(principal.encode()).hexdigest(), subject


class DetachedSession:
    """Explicitly reject client interactions instead of retaining an SDK session."""

    def __getattr__(self, name: str):
        raise RuntimeError("Client interactions are not supported inside background Tasks")


@dataclass(frozen=True)
class ContextSnapshot:
    owner: str
    user_id: str | None
    session_id: str
    headers: tuple[tuple[str, str], ...]

    @classmethod
    async def capture(
        cls,
        manager: sessions.MCPSessionManager,
        arguments: dict[str, Any],
        config: TasksConfig,
    ) -> ContextSnapshot:
        owner, user = caller_identity()
        headers = dict(get_request_headers() or {})
        if len(json.dumps(headers).encode()) > config.max_header_bytes:
            raise TaskError("header_limit", "Task context headers exceeded their configured limit")
        explicit = arguments.get("session_id")
        current = explicit or manager.get_current_session()
        if current:
            metadata = await manager.get_session_metadata(current)
            if metadata.user_id != user:
                if explicit:
                    raise TaskError("session_owner", "Task session is not owned by this caller")
                current = None
        # Allocate only AFTER task admission, so rejected anonymous submissions
        # cannot exhaust the session store outside the task admission quotas.
        return cls(owner, user, current or "", tuple(headers.items()))

    async def allocate(self, manager: sessions.MCPSessionManager) -> ContextSnapshot:
        if self.session_id:
            return self
        # Never use the process-global last-session fallback.
        session_id = await manager.create_session(user_id=self.user_id)
        return ContextSnapshot(self.owner, self.user_id, session_id, self.headers)


@dataclass(frozen=True)
class BackgroundContext:
    snapshot: ContextSnapshot
    config: TasksConfig
    progress: Callable[[str], Awaitable[Any]]
    check_active: Callable[[], None]


def background_context() -> BackgroundContext | None:
    return _background.get()


@asynccontextmanager
async def bind_context(
    snapshot: ContextSnapshot,
    config: TasksConfig,
    progress: Callable[[str], Awaitable[Any]],
    check_active: Callable[[], None],
) -> AsyncIterator[None]:
    token = _background.set(BackgroundContext(snapshot, config, progress, check_active))
    user_token = sessions.set_user_context(snapshot.user_id)
    set_request_headers(dict(snapshot.headers))
    set_request_context(MCPRequestContext(session=DetachedSession(), task_progress=progress))
    session_token = sessions._session_ctx.set(snapshot.session_id)
    try:
        yield
    finally:
        sessions._session_ctx.reset(session_token)
        sessions.reset_user_context(user_token)
        _background.reset(token)
        set_request_context(None)
        set_request_headers({})
