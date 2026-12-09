"""Redis-free tests for caller identity and in-memory context snapshots."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from chuk_mcp_runtime.server.request_context import (
    get_request_context,
    get_request_headers,
    set_request_headers,
)
from chuk_mcp_runtime.session import native_session_management as sessions
from chuk_mcp_runtime.tasks.context import (
    ContextSnapshot,
    DetachedSession,
    background_context,
    bind_context,
    caller_identity,
    set_verified_claims,
)
from chuk_mcp_runtime.tasks.errors import TaskError
from chuk_mcp_runtime.types import TasksConfig


@pytest.fixture
def claims():
    # Async tests run in a copied context, so a token cannot be reset from here.
    yield set_verified_claims
    set_verified_claims(None)


@pytest.fixture
def headers():
    set_request_headers({})
    yield set_request_headers
    set_request_headers({})


class Manager:
    def __init__(self, current=None, owners=None):
        self.current = current
        self.owners = owners or {}
        self.created = []

    def get_current_session(self):
        return self.current

    async def get_session_metadata(self, session_id):
        return SimpleNamespace(user_id=self.owners[session_id])

    async def create_session(self, user_id=None):
        self.created.append(user_id)
        return "allocated"


def test_anonymous_caller_has_empty_identity():
    assert caller_identity() == ("", None)


def test_identity_hashes_issuer_and_subject(claims):
    claims({"iss": "https://issuer", "sub": "alice"})
    owner, user = caller_identity()
    expected = hashlib.sha256(
        json.dumps(["https://issuer", "alice"], separators=(",", ":")).encode()
    )
    assert (owner, user) == (expected.hexdigest(), "alice")


def test_identity_falls_back_through_subject_claims(claims):
    claims({"user_id": "bob"})
    assert caller_identity()[1] == "bob"


@pytest.mark.parametrize("value", [{}, {"sub": "   "}, {"sub": 7}])
def test_authenticated_caller_requires_stable_subject(claims, value):
    claims(value)
    with pytest.raises(TaskError) as exc:
        caller_identity()
    assert exc.value.reason == "identity"


def test_detached_session_rejects_client_interaction():
    with pytest.raises(RuntimeError, match="not supported"):
        DetachedSession().send_notification


@pytest.mark.asyncio
async def test_capture_anonymous_without_session(headers):
    headers({"x-a": "1"})
    snap = await ContextSnapshot.capture(Manager(), {}, TasksConfig())
    assert snap == ContextSnapshot("", None, "", (("x-a", "1"),))


@pytest.mark.asyncio
async def test_capture_reuses_current_session_with_matching_owner():
    manager = Manager(current="s1", owners={"s1": None})
    assert (await ContextSnapshot.capture(manager, {}, TasksConfig())).session_id == "s1"


@pytest.mark.asyncio
async def test_capture_prefers_explicit_session(claims):
    claims({"sub": "alice"})
    manager = Manager(current="s1", owners={"s1": "bob", "s2": "alice"})
    snap = await ContextSnapshot.capture(manager, {"session_id": "s2"}, TasksConfig())
    assert (snap.session_id, snap.user_id) == ("s2", "alice")


@pytest.mark.asyncio
async def test_capture_rejects_explicit_session_owned_by_someone_else(claims):
    claims({"sub": "alice"})
    manager = Manager(owners={"s2": "bob"})
    with pytest.raises(TaskError) as exc:
        await ContextSnapshot.capture(manager, {"session_id": "s2"}, TasksConfig())
    assert exc.value.reason == "session_owner"


@pytest.mark.asyncio
async def test_capture_drops_foreign_ambient_session(claims):
    claims({"sub": "alice"})
    manager = Manager(current="s1", owners={"s1": "bob"})
    assert (await ContextSnapshot.capture(manager, {}, TasksConfig())).session_id == ""


@pytest.mark.asyncio
async def test_capture_enforces_header_budget(headers):
    headers({"x-big": "x" * 200})
    with pytest.raises(TaskError) as exc:
        await ContextSnapshot.capture(Manager(), {}, TasksConfig(max_header_bytes=64))
    assert exc.value.reason == "header_limit"


@pytest.mark.asyncio
async def test_allocate_creates_only_when_missing():
    manager = Manager()
    existing = ContextSnapshot("o", "alice", "kept", ())
    assert await existing.allocate(manager) is existing
    allocated = await ContextSnapshot("o", "alice", "", (("h", "v"),)).allocate(manager)
    assert (allocated.session_id, allocated.owner, allocated.headers) == (
        "allocated",
        "o",
        (("h", "v"),),
    )
    assert manager.created == ["alice"]


@pytest.mark.asyncio
async def test_bind_context_scopes_and_restores_ambient_state():
    seen = []

    async def progress(message):
        seen.append(message)

    snapshot = ContextSnapshot("o", "alice", "sess", (("x-k", "v"),))
    config = TasksConfig()
    assert background_context() is None
    async with bind_context(snapshot, config, progress, lambda: None):
        bound = background_context()
        assert bound.snapshot is snapshot and bound.config is config
        assert sessions.get_session_or_none() == "sess"
        assert sessions.get_user_or_none() == "alice"
        assert get_request_headers() == {"x-k": "v"}
        context = get_request_context()
        assert isinstance(context.session, DetachedSession)
        await context.task_progress("hello")
    assert seen == ["hello"]
    assert background_context() is None
    assert sessions.get_session_or_none() is None
    assert sessions.get_user_or_none() is None
    assert get_request_context() is None
    assert get_request_headers() == {}
