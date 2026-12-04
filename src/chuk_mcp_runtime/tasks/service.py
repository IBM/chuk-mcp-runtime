"""Bounded local execution. Redis records never reconstruct or replay a call."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import secrets
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import Context
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from mcp.types import CallToolResult, TextContent

from chuk_mcp_runtime.common.tool_results import serialize_task_result
from chuk_mcp_runtime.session.native_session_management import SessionNotFoundError
from chuk_mcp_runtime.tasks.context import ContextSnapshot, bind_context
from chuk_mcp_runtime.tasks.errors import TaskError, TaskExecutionError, TaskStoreUnavailableError
from chuk_mcp_runtime.tasks.models import TaskRecord
from chuk_mcp_runtime.tasks.store import TaskStore
from chuk_mcp_runtime.types import TasksConfig

# Log exception types only; messages can include credentials or session identifiers.
logger = logging.getLogger(__name__)


@dataclass
class Execution:
    token: str
    snapshot: ContextSnapshot
    lease_until: float
    deadline: float
    task: asyncio.Task | None = None
    entered: bool = False
    finalizing: bool = False
    reason: str | None = None

    def check_active(self) -> None:
        """Check synchronously at the last boundary before starting user code."""
        if self.reason is not None:
            raise asyncio.CancelledError()
        now = time.monotonic()
        if now >= self.lease_until:
            raise TaskExecutionError("lease_lost", "Task execution lease has expired")
        if now >= self.deadline:
            raise TimeoutError()


class TaskService:
    def __init__(self, store: TaskStore, config: TasksConfig, session_manager: Any = None):
        self.store = store
        self.config = config
        self.session_manager = session_manager
        self.closing = False
        self._slots = 0
        self._executions: dict[str, Execution] = {}
        self._controls: set[asyncio.Task] = set()
        self._maintenance: asyncio.Task | None = None

    def _track(self, coroutine: Coroutine[Any, Any, Any]) -> asyncio.Task:
        task = asyncio.create_task(coroutine, context=Context(), name="mcp-task-control")
        self._controls.add(task)

        def done(t: asyncio.Task) -> None:
            self._controls.discard(t)
            if not t.cancelled():
                t.exception()  # Retrieve exceptions even after a requester disconnected.

        task.add_done_callback(done)
        return task

    async def start(self) -> None:
        if self._maintenance is None:
            self._maintenance = asyncio.create_task(
                self._reaper(), context=Context(), name="mcp-task-reaper"
            )

    async def submit(
        self,
        invoke: Callable[[], Awaitable[CallToolResult]],
        snapshot: ContextSnapshot,
        timeout: float,
        tool_name: str,
    ) -> TaskRecord:
        if not math.isfinite(timeout) or timeout <= 0:
            raise TaskError("timeout", "Background Tasks require a positive finite timeout")
        if self.closing or not self.config.accept_new:
            raise TaskError("draining", "Background task admission is disabled")
        if self._slots >= self.config.concurrency:
            raise TaskError("capacity", "Task execution capacity exhausted")
        # No await between admission check and reservation.
        self._slots += 1
        return await asyncio.shield(self._track(self._admit(invoke, snapshot, timeout, tool_name)))

    async def _admit(
        self,
        invoke: Callable[[], Awaitable[CallToolResult]],
        snapshot: ContextSnapshot,
        timeout: float,
        tool_name: str,
    ) -> TaskRecord:
        task_id, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        began = time.monotonic()
        record = None
        try:
            record = await self.store.create(task_id, token, snapshot.owner, timeout)
            if not snapshot.session_id and self.session_manager:
                async with asyncio.timeout(self.config.redis_timeout_seconds):
                    snapshot = await snapshot.allocate(self.session_manager)
            execution = Execution(
                token,
                snapshot,
                began + self.config.lease_seconds - self.config.redis_timeout_seconds,
                began + timeout,
            )
            self._executions[task_id] = execution
            execution.task = asyncio.create_task(
                self._execute(task_id, execution, invoke, timeout, tool_name),
                context=Context(),
                name="mcp-task-execution",
            )

            def done(t: asyncio.Task) -> None:
                self._executions.pop(task_id, None)
                self._slots -= 1
                if not t.cancelled():
                    t.exception()

            execution.task.add_done_callback(done)
            return record
        except BaseException as exc:
            self._slots -= 1
            if isinstance(exc, Exception) and not isinstance(exc, TaskError):
                logger.error("Unexpected task admission failure (%s)", type(exc).__name__)
            if record is not None:
                failure = TaskExecutionError("context", "Task execution context is unavailable")
                await asyncio.shield(
                    self._track(
                        self._finalize(
                            task_id, token, {"status": "failed", "error": failure.error_data()}
                        )
                    )
                )
            raise

    def _signal(self, execution: Execution, reason: str) -> None:
        if execution.reason is None:
            execution.reason = reason
            # Cancelling a task before its body enters skips its finally block.
            # In that case the body will observe reason before invocation.
            if execution.entered and not execution.finalizing and execution.task:
                execution.task.cancel()

    async def cancel(self, task_id: str, owner: str) -> None:
        if self.closing:
            raise TaskError("draining", "Task controls are shutting down")
        await asyncio.shield(self._track(self._cancel(task_id, owner)))

    async def _cancel(self, task_id: str, owner: str) -> None:
        record = await self.store.cancel(task_id, owner)
        execution = self._executions.get(task_id)
        if record.status == "working" and execution:
            self._signal(execution, "user_cancel")

    async def _heartbeat(self, task_id: str, execution: Execution) -> None:
        while True:
            await asyncio.sleep(self.config.heartbeat_seconds)
            began = time.monotonic()
            try:
                record = await self.store.renew(task_id, execution.token)
                if record.status != "working":
                    self._signal(execution, "lease_lost")
                    return
                execution.lease_until = (
                    began + self.config.lease_seconds - self.config.redis_timeout_seconds
                )
                if record.cancelled:
                    self._signal(execution, "user_cancel")
                if self.session_manager:
                    metadata = await self.session_manager.get_session_metadata(
                        execution.snapshot.session_id
                    )
                    if metadata.expires_at:
                        expires = datetime.fromisoformat(metadata.expires_at.replace("Z", "+00:00"))
                        if (
                            expires - datetime.now(timezone.utc)
                        ).total_seconds() < 2 * self.config.lease_seconds:
                            if not await self.session_manager.extend_session(
                                execution.snapshot.session_id
                            ):
                                self._signal(execution, "session_expired")
            except TaskStoreUnavailableError:
                # The independent monotonic watchdog still fires if Redis is hung.
                continue
            except TaskError:
                self._signal(execution, "lease_lost")
                return
            except Exception as exc:
                if not isinstance(exc, SessionNotFoundError):
                    logger.error("Unexpected task heartbeat failure (%s)", type(exc).__name__)
                self._signal(execution, "session_expired")
                return

    async def _watchdog(self, execution: Execution) -> None:
        while True:
            await asyncio.sleep(max(0.001, execution.lease_until - time.monotonic()))
            if time.monotonic() >= execution.lease_until:
                self._signal(execution, "lease_lost")
                return

    async def _execute(
        self,
        task_id: str,
        execution: Execution,
        invoke: Callable[[], Awaitable[CallToolResult]],
        timeout: float,
        tool_name: str,
    ) -> None:
        execution.entered = True
        helpers: list[asyncio.Task] = []
        outcome: dict[str, Any]
        try:
            if execution.reason:
                raise asyncio.CancelledError()
            helpers.append(asyncio.create_task(self._watchdog(execution), context=Context()))
            record = await self.store.start(task_id, execution.token)
            if record.status != "working":
                return
            if record.cancelled:
                execution.reason = "user_cancel"
                raise asyncio.CancelledError()
            helpers.append(
                asyncio.create_task(self._heartbeat(task_id, execution), context=Context())
            )

            async def progress(message: str) -> None:
                await self.store.progress(task_id, execution.token, message)

            async with bind_context(
                execution.snapshot, self.config, progress, execution.check_active
            ):
                try:
                    async with asyncio.timeout_at(execution.deadline):
                        execution.check_active()
                        result = await invoke()
                except TimeoutError:
                    # Preserve the runtime's existing tool exception convention.
                    result = CallToolResult(
                        content=[
                            TextContent(
                                type="text",
                                text=(
                                    f"Tool execution error: Tool '{tool_name}' "
                                    f"timed out after {timeout:.1f}s"
                                ),
                            )
                        ]
                    )
                if execution.reason and execution.reason != "user_cancel":
                    raise TaskExecutionError(execution.reason, "Task execution was interrupted")
                outcome = {
                    "status": "completed",
                    "result": serialize_task_result(result, self.config.max_result_bytes),
                }
        except asyncio.CancelledError:
            if execution.reason == "user_cancel":
                outcome = {"status": "cancelled"}
            else:
                failure = TaskExecutionError(
                    execution.reason or "worker_shutdown",
                    "Task worker was interrupted; outcome may be uncertain",
                )
                outcome = {"status": "failed", "error": failure.error_data()}
        except TaskExecutionError as exc:
            if exc.reason == "cancelled":
                outcome = {"status": "cancelled"}
            else:
                outcome = {"status": "failed", "error": exc.error_data()}
        except Exception as exc:
            if not isinstance(exc, TaskError):
                logger.error("Unexpected task execution failure (%s)", type(exc).__name__)
            failure = TaskExecutionError(
                "execution", "Task infrastructure failed; outcome may be uncertain"
            )
            outcome = {"status": "failed", "error": failure.error_data()}
        finally:
            execution.finalizing = True
            for helper in helpers:
                helper.cancel()
            if helpers:
                await asyncio.gather(*helpers, return_exceptions=True)
        # Accepted finalization outlives any second cancellation of this worker.
        await asyncio.shield(self._track(self._finalize(task_id, execution.token, outcome)))

    async def _finalize(self, task_id: str, token: str, outcome: dict[str, Any]) -> None:
        try:
            await self.store.finish(task_id, token, **outcome)
        except TaskError:
            # Another terminal outcome, expiry, or an unavailable Redis wins.
            # Recovery/reaping records failure later. Never recreate or rerun.
            logger.warning("Task outcome could not be recorded; recovery will reconcile state")

    async def _reaper(self) -> None:
        unavailable = False
        while True:
            try:
                await self.store.reap()
                unavailable = False
            except TaskError:
                if not unavailable:
                    logger.warning("Task storage unavailable; inline tool calls remain available")
                unavailable = True
            await asyncio.sleep(self.config.reaper_seconds)

    async def close(self) -> None:
        self.closing = True
        # Shield cleanup from the AnyIO lifespan cancellation scope.
        import anyio

        with anyio.CancelScope(shield=True):
            while self._controls:
                await asyncio.gather(*list(self._controls), return_exceptions=True)
            running = [e.task for e in self._executions.values() if e.task]
            if running:
                _, pending = await asyncio.wait(running, timeout=self.config.shutdown_grace_seconds)
                for execution in list(self._executions.values()):
                    if execution.task in pending:
                        self._signal(execution, "worker_shutdown")
                # Cooperative execution is required. Do not free slots or close
                # storage while cancellation-resistant work is still running.
                await asyncio.gather(*running, return_exceptions=True)
            while self._controls:
                await asyncio.gather(*list(self._controls), return_exceptions=True)
            if self._maintenance:
                self._maintenance.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._maintenance
            await self.store.close()
