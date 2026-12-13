"""
Asyncio TCP server lifecycle and multi-connection coordination.

This module coordinates accept-loop lifecycle, per-connection registration,
and optional heartbeat sender ownership for server-side sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from functools import partial
from collections.abc import Awaitable
from types import TracebackType
from typing import cast

from aionetx.api.bytes_like import BytesLike
from aionetx.api.component_lifecycle_changed_event import ComponentLifecycleChangedEvent
from aionetx.api.component_lifecycle_state import ComponentLifecycleState
from aionetx.api.connection_protocol import ConnectionProtocol
from aionetx.api.diagnostics import DispatcherRuntimeStats
from aionetx.api.errors import NetworkRuntimeError
from aionetx.api.heartbeat_provider_protocol import HeartbeatProviderProtocol
from aionetx.api.network_event_handler_protocol import NetworkEventHandlerProtocol
from aionetx.api.tcp_server import TcpServerProtocol, TcpServerSettings
from aionetx.implementations.asyncio_impl._tcp_server_helpers import (
    broadcast_to_connections,
    handle_accepted_client,
    report_teardown_errors,
    start_server_heartbeat_if_needed,
    stop_server_heartbeat_senders,
    wait_until_server_running,
)
from aionetx.implementations.asyncio_impl._tcp_server_stop_state import (
    TcpServerStopExecutionState as _TcpServerStopExecutionState,
    TcpServerStopPlan as _TcpServerStopPlan,
    TcpServerStopProvenance as _TcpServerStopProvenance,
)
from aionetx.implementations.asyncio_impl.asyncio_heartbeat_sender import AsyncioHeartbeatSender
from aionetx.implementations.asyncio_impl.asyncio_tcp_connection import AsyncioTcpConnection
from aionetx.implementations.asyncio_impl.identifier_utils import (
    tcp_server_component_id,
    tcp_server_connection_id,
)
from aionetx.implementations.asyncio_impl.event_dispatcher import AsyncioEventDispatcher
from aionetx.implementations.asyncio_impl.lifecycle_internal import LifecycleRole
from aionetx.implementations.asyncio_impl.lifecycle_internal import (
    LifecycleTransitionPublisher,
    apply_stopped_transition_if_stopping,
    apply_stopping_transition_if_active,
    emit_lifecycle_event,
)
from aionetx.implementations.asyncio_impl._deferred_stop_completion import (
    complete_deferred_tcp_stop,
    publish_stop_event,
    schedule_deferred_stop_completion,
    wait_for_deferred_closes,
)
from aionetx.implementations.asyncio_impl.runtime_utils import (
    assert_running_on_owner_loop,
    await_future_completion_preserving_cancellation,
    await_task_completion_preserving_cancellation,
    configure_listener_bind_socket,
    validate_heartbeat_provider,
)

logger = logging.getLogger(__name__)


class AsyncioTcpServer(TcpServerProtocol):
    """Managed asyncio TCP server with explicit connection tracking."""

    def __init__(
        self,
        settings: TcpServerSettings,
        event_handler: NetworkEventHandlerProtocol,
        heartbeat_provider: HeartbeatProviderProtocol | None = None,
    ) -> None:
        settings.validate()
        validate_heartbeat_provider(
            heartbeat_settings=settings.heartbeat,
            heartbeat_provider=heartbeat_provider,
        )
        self._settings = settings
        self._heartbeat_provider = heartbeat_provider
        self._server: asyncio.AbstractServer | None = None
        self._has_started = False
        self._status_changed = asyncio.Event()
        self._status_version = 0
        self._lifecycle_state = ComponentLifecycleState.STOPPED
        self._connections: dict[str, AsyncioTcpConnection] = {}
        self._heartbeat_senders: dict[str, AsyncioHeartbeatSender] = {}
        self._connection_sequence = 0
        self._state_lock = asyncio.Lock()
        self._stop_waiter: asyncio.Future[None] | None = None
        self._stop_owner_task: asyncio.Task[object] | None = None
        self._deferred_stop_completion_tasks: set[asyncio.Task[None]] = set()
        self._component_id = tcp_server_component_id(settings.host, settings.port)
        self._logger = logging.LoggerAdapter(
            logger, {"component": "tcp_server", "host": settings.host, "port": settings.port}
        )
        self._event_dispatcher = AsyncioEventDispatcher(
            event_handler=event_handler,
            delivery=settings.event_delivery,
            logger=self._logger,
            error_source=self._component_id,
            stop_component_callback=self.stop,
        )
        self._lifecycle_publisher = LifecycleTransitionPublisher(
            component_name=self._component_id,
            resource_id=self._component_id,
            role=LifecycleRole.TCP_SERVER,
            get_state=lambda: self._lifecycle_state,
            set_state=lambda state: setattr(self, "_lifecycle_state", state),
            on_state_applied=lambda _state: self._notify_status_changed(),
        )
        self._owner_loop: asyncio.AbstractEventLoop | None = None

    @property
    def connections(self) -> tuple[ConnectionProtocol, ...]:
        """Return an immutable snapshot of connections known to the server."""
        return tuple(self._connections.values())

    @property
    def lifecycle_state(self) -> ComponentLifecycleState:
        """Current component lifecycle state exposed by the managed server."""
        return self._lifecycle_state

    def __repr__(self) -> str:
        return (
            f"AsyncioTcpServer("
            f"host={self._settings.host!r}, "
            f"port={self._settings.port!r}, "
            f"state={self._lifecycle_state.value!r})"
        )

    @property
    def dispatcher_runtime_stats(self) -> DispatcherRuntimeStats:
        """Dispatcher operational snapshot for runtime diagnostics."""
        return self._event_dispatcher.runtime_stats

    def _assert_owner_loop(self) -> None:
        """Raise RuntimeError if called outside the owner event loop."""
        self._owner_loop = assert_running_on_owner_loop(
            class_name=type(self).__name__, owner_loop=self._owner_loop
        )

    async def start(self) -> None:
        """Start the accept loop and publish lifecycle transitions."""
        self._assert_owner_loop()
        # Keep dispatcher startup and the STARTING transition in one locked
        # section so stop() cannot observe a half-started server.
        lifecycle_event: ComponentLifecycleChangedEvent | None = None
        while True:
            async with self._state_lock:
                stop_waiter = self._stop_waiter
                if stop_waiter is not None and stop_waiter.done():
                    self._stop_waiter = None
                    self._stop_owner_task = None
                    stop_waiter.result()
                    stop_waiter = None
                if stop_waiter is None and self._lifecycle_state not in (
                    ComponentLifecycleState.STARTING,
                    ComponentLifecycleState.RUNNING,
                ):
                    stop_waiter = next(
                        (task for task in self._deferred_stop_completion_tasks if not task.done()),
                        None,
                    )
                if stop_waiter is None:
                    if self._lifecycle_state in (
                        ComponentLifecycleState.STARTING,
                        ComponentLifecycleState.RUNNING,
                    ):
                        self._logger.debug("TCP server start called while already running.")
                        return
                    if self._lifecycle_state == ComponentLifecycleState.STOPPING:
                        raise NetworkRuntimeError(
                            "Cannot start TCP server while shutdown is in progress."
                        )
                    self._logger.debug("Starting TCP server.")
                    self._has_started = True
                    await self._event_dispatcher.start()
                    lifecycle_event = self._apply_lifecycle_state(ComponentLifecycleState.STARTING)
                    self._notify_status_changed()
                    break
                if (
                    self._current_stop_is_handler_originated()
                    or self._stop_owner_task is asyncio.current_task()
                    or stop_waiter is asyncio.current_task()
                ):
                    raise NetworkRuntimeError(
                        "Cannot start TCP server from its active shutdown path."
                    )
            await asyncio.shield(stop_waiter)
        try:
            if lifecycle_event is not None:
                await self._event_dispatcher.emit_and_wait(
                    lifecycle_event, drop_on_backpressure=False
                )
        except (Exception, asyncio.CancelledError):
            await self._rollback_failed_startup()
            raise
        startup_was_stopped = False
        stop_waiter = None
        async with self._state_lock:
            state_after_starting: ComponentLifecycleState = self._lifecycle_state
            if state_after_starting != ComponentLifecycleState.STARTING:
                startup_was_stopped = True
                stop_waiter = self._stop_waiter
        if startup_was_stopped:
            if stop_waiter is not None:
                await asyncio.shield(stop_waiter)
            return
        server: asyncio.AbstractServer | None = None
        listening_socket: socket.socket | None = None
        try:
            listening_socket = self._create_listening_socket()
            server = await asyncio.start_server(
                self._handle_client,
                sock=listening_socket,
            )
        except (Exception, asyncio.CancelledError):
            # CancelledError is not an Exception on supported Python versions,
            # but startup cancellation still owns rollback before propagating.
            lifecycle_event = None
            if listening_socket is not None:
                with contextlib.suppress(Exception):
                    listening_socket.close()
            async with self._state_lock:
                self._server = None
                lifecycle_event = self._apply_lifecycle_state(ComponentLifecycleState.STOPPED)
            try:
                await self._emit_lifecycle_event(lifecycle_event)
            finally:
                await self._stop_dispatcher_during_startup_rollback()
                self._notify_status_changed()
            raise

        lifecycle_event = None
        async with self._state_lock:
            state_after_socket_bind: ComponentLifecycleState = self._lifecycle_state
            if state_after_socket_bind != ComponentLifecycleState.STARTING:
                # stop() may have completed while ``asyncio.start_server()``
                # was still in flight. Close this just-created server locally
                # because the stop path could not yet see it.
                server.close()
                await server.wait_closed()
                return
            self._server = server
            lifecycle_event = self._apply_lifecycle_state(ComponentLifecycleState.RUNNING)
            self._notify_status_changed()
        try:
            await self._emit_lifecycle_event(lifecycle_event)
        except (Exception, asyncio.CancelledError):
            await self._rollback_failed_startup(server=server)
            raise

    async def stop(self) -> None:
        """Stop accepting clients and best-effort close active resources."""
        self._assert_owner_loop()
        plan = await self._plan_stop()
        provenance = self._capture_stop_provenance()

        if plan.waits_for_owner:
            if not provenance.handler_originated and plan.stop_waiter is not None:
                wait_error: BaseException | None = None
                try:
                    await asyncio.shield(plan.stop_waiter)
                except (Exception, asyncio.CancelledError) as error:
                    wait_error = error
                    raise
                finally:
                    if plan.stop_waiter.done():
                        await self._await_deferred_stop_completion_tasks(first_error=wait_error)
            return
        if not plan.owns_stop:
            return

        stop_state = _TcpServerStopExecutionState()
        stop_error: BaseException | None = None
        try:
            await self._execute_owned_stop(plan=plan, provenance=provenance, state=stop_state)
            if (
                provenance.active_inline_handler
                and plan.stop_waiter is not None
                and not plan.stop_waiter.done()
            ):
                await await_future_completion_preserving_cancellation(plan.stop_waiter)
            if stop_state.raise_cancel_after_stop_waiter:
                raise asyncio.CancelledError
            self._notify_status_changed()
            self._logger.debug("TCP server stopped.")
        except (Exception, asyncio.CancelledError) as error:
            stop_error = error
            if plan.stop_waiter is not None and not plan.stop_waiter.done():
                if isinstance(error, asyncio.CancelledError):
                    if not stop_state.stop_waiter_completion_deferred:
                        plan.stop_waiter.set_result(None)
                else:
                    plan.stop_waiter.set_exception(error)
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        plan.stop_waiter.exception()
            raise
        else:
            if plan.stop_waiter is not None and not plan.stop_waiter.done():
                if stop_state.stop_waiter_completion_deferred:
                    pass
                elif provenance.defers_terminal_events and stop_state.deferred_close_waiters:
                    self._complete_stop_waiter_after_deferred_closes(
                        plan.stop_waiter, stop_state.deferred_close_waiters
                    )
                    stop_state.stop_waiter_completion_deferred = True
                else:
                    plan.stop_waiter.set_result(None)
        finally:
            if not stop_state.stop_waiter_completion_deferred:
                async with self._state_lock:
                    if self._stop_waiter is plan.stop_waiter:
                        self._stop_waiter = None
                        self._stop_owner_task = None
            if not provenance.handler_originated and (
                plan.stop_waiter is None or plan.stop_waiter.done()
            ):
                await self._await_deferred_stop_completion_tasks(first_error=stop_error)

    def _retain_deferred_stop_completion_task(self, task: asyncio.Task[None]) -> None:
        self._deferred_stop_completion_tasks.add(task)
        task.add_done_callback(self._deferred_stop_completion_tasks.discard)

    async def _await_deferred_stop_completion_tasks(
        self, *, first_error: BaseException | None = None
    ) -> None:
        current_task = asyncio.current_task()
        if current_task in self._deferred_stop_completion_tasks:
            return
        cancelled = isinstance(first_error, asyncio.CancelledError)
        failure = None if cancelled else first_error
        while tasks := tuple(
            task for task in self._deferred_stop_completion_tasks if not task.done()
        ):
            for task in tasks:
                try:
                    await await_task_completion_preserving_cancellation(
                        cast(asyncio.Task[object], task)
                    )
                except asyncio.CancelledError:
                    cancelled = True
                except Exception as error:
                    if failure is None:
                        failure = error
        if failure is not None:
            raise failure
        if cancelled:
            raise asyncio.CancelledError

    async def _plan_stop(self) -> _TcpServerStopPlan:
        """Resolve stop ownership, lifecycle transition, and owned resources."""
        plan = _TcpServerStopPlan()
        current_task = asyncio.current_task()
        async with self._state_lock:
            self._logger.debug("Stopping TCP server.")
            if self._stop_waiter is not None:
                if current_task is self._stop_owner_task:
                    return plan
                plan.stop_waiter = self._stop_waiter
                return plan
            if self._is_fully_stopped_locked():
                return plan

            plan.stop_waiter = asyncio.get_running_loop().create_future()
            plan.owns_stop = True
            self._stop_waiter = plan.stop_waiter
            self._stop_owner_task = current_task
            plan.server = self._server
            self._server = None
            plan.stopping_event = apply_stopping_transition_if_active(
                get_state=lambda: self._lifecycle_state,
                apply_transition=self._apply_lifecycle_state,
            )
            plan.should_transition_to_stopped = (
                self._lifecycle_state == ComponentLifecycleState.STOPPING
            )
            plan.heartbeat_senders = tuple(self._heartbeat_senders.values())
            self._heartbeat_senders.clear()
            plan.connections = tuple(self._connections.values())
            self._connections.clear()
        return plan

    def _is_fully_stopped_locked(self) -> bool:
        """Return whether runtime state already represents a fully stopped server."""
        return (
            self._lifecycle_state == ComponentLifecycleState.STOPPED
            and self._server is None
            and not self._connections
            and not self._heartbeat_senders
            and not any(not task.done() for task in self._deferred_stop_completion_tasks)
            and not self._event_dispatcher.is_running
        )

    def _current_stop_is_handler_originated(self) -> bool:
        """Return whether the current task owns or inherits handler-origin context."""
        return (
            self._event_dispatcher.current_task_is_dispatching_handler()
            or self._event_dispatcher.current_task_has_handler_origin_context()
            or self._event_dispatcher.current_task_inherits_handler_origin_context()
        )

    def _capture_stop_provenance(self) -> _TcpServerStopProvenance:
        """Capture handler-origin facts for the current stop caller."""
        handler_originated = self._current_stop_is_handler_originated()
        active_inline_handler = (
            not handler_originated
            and self._event_dispatcher.has_active_handler_context()
            and self._event_dispatcher.current_task_would_deliver_inline()
        )
        return _TcpServerStopProvenance(
            handler_originated=handler_originated,
            active_inline_handler=active_inline_handler,
        )

    async def _execute_owned_stop(
        self,
        *,
        plan: _TcpServerStopPlan,
        provenance: _TcpServerStopProvenance,
        state: _TcpServerStopExecutionState,
    ) -> None:
        """Run the owned TCP server stop path described by ``plan``."""
        first_error: BaseException | None = None
        if provenance.defers_terminal_events:
            first_error = await self._stop_dispatcher_from_handler_origin(
                state=state, first_error=first_error
            )
        else:
            first_error = await self._emit_stop_started_event(
                plan=plan, state=state, first_error=first_error
            )
        first_error = await self._teardown_server_stop_resources(
            plan=plan,
            provenance=provenance,
            state=state,
            first_error=first_error,
        )
        if plan.should_transition_to_stopped:
            stopped_event = await self._apply_stopped_transition_for_stop()
            first_error = await self._finish_stop_with_dispatcher(
                plan=plan,
                provenance=provenance,
                state=state,
                stopped_event=stopped_event,
                first_error=first_error,
            )
        elif not provenance.defers_terminal_events:
            first_error = await self._finish_stop_with_dispatcher(
                plan=plan,
                provenance=provenance,
                state=state,
                stopped_event=None,
                first_error=first_error,
            )
        elif provenance.defers_terminal_events and first_error is None:
            if not state.dispatcher_stopped_from_handler_origin:
                first_error = await self._stop_dispatcher_from_handler_origin(
                    state=state, first_error=first_error
                )
            if first_error is None:
                self._schedule_deferred_stop_events(
                    plan=plan,
                    state=state,
                    stopped_event=None,
                )
        if first_error is not None:
            raise first_error

    async def _emit_stop_started_event(
        self,
        *,
        plan: _TcpServerStopPlan,
        state: _TcpServerStopExecutionState,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Publish the STOPPING lifecycle event when immediate publication is allowed."""
        try:
            await publish_stop_event(
                self._event_dispatcher, self._emit_lifecycle_event(plan.stopping_event)
            )
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                return error
        return first_error

    async def _stop_dispatcher_from_handler_origin(
        self,
        *,
        state: _TcpServerStopExecutionState,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Stop the dispatcher through its handler-origin path for deferred stops."""
        try:
            await self._event_dispatcher.stop_from_handler_origin()
            state.dispatcher_stopped_from_handler_origin = True
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                return error
        return first_error

    async def _teardown_server_stop_resources(
        self,
        *,
        plan: _TcpServerStopPlan,
        provenance: _TcpServerStopProvenance,
        state: _TcpServerStopExecutionState,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Detach listener resources, heartbeat senders, and active connections."""
        try:
            if plan.server is not None:
                plan.server.close()
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        try:
            await stop_server_heartbeat_senders(
                senders=plan.heartbeat_senders,
                event_dispatcher=self._event_dispatcher,
                logger=self._logger,
                component_id=self._component_id,
            )
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        try:
            if plan.connections:
                await self._close_stop_plan_connections(
                    plan=plan,
                    provenance=provenance,
                    state=state,
                )
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        try:
            if plan.server is not None:
                await plan.server.wait_closed()
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        return first_error

    async def _close_stop_plan_connections(
        self,
        *,
        plan: _TcpServerStopPlan,
        provenance: _TcpServerStopProvenance,
        state: _TcpServerStopExecutionState,
    ) -> None:
        """Close server-owned connections captured by the stop plan."""
        close_context = (
            self._event_dispatcher.inline_delivery_context()
            if provenance.defers_terminal_events
            else contextlib.nullcontext()
        )
        with close_context:
            close_results = await asyncio.gather(
                *(connection.close() for connection in plan.connections),
                return_exceptions=True,
            )
        state.deferred_close_waiters = await self._pending_deferred_close_waiters(plan.connections)
        await report_teardown_errors(
            event_dispatcher=self._event_dispatcher,
            logger=self._logger,
            component_id=self._component_id,
            operation="TCP connection close",
            targets=(connection.connection_id for connection in plan.connections),
            results=close_results,
        )

    async def _apply_stopped_transition_for_stop(
        self,
    ) -> ComponentLifecycleChangedEvent | None:
        """Apply STOPPED for a stop plan that moved the server to STOPPING."""
        async with self._state_lock:
            return apply_stopped_transition_if_stopping(
                get_state=lambda: self._lifecycle_state,
                apply_transition=self._apply_lifecycle_state,
            )

    async def _finish_stop_with_dispatcher(
        self,
        *,
        plan: _TcpServerStopPlan,
        provenance: _TcpServerStopProvenance,
        state: _TcpServerStopExecutionState,
        stopped_event: ComponentLifecycleChangedEvent | None,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Publish terminal stop events and stop the dispatcher when required."""
        if provenance.defers_terminal_events:
            if first_error is None:
                self._schedule_deferred_stop_events(
                    plan=plan,
                    state=state,
                    stopped_event=stopped_event,
                )
                return None
            return first_error

        if first_error is None:
            try:
                await publish_stop_event(
                    self._event_dispatcher, self._emit_lifecycle_event(stopped_event)
                )
            except asyncio.CancelledError:
                state.raise_cancel_after_stop_waiter = True
            except Exception as error:
                first_error = error
        dispatcher_stop = asyncio.create_task(self._event_dispatcher.stop())
        try:
            await await_task_completion_preserving_cancellation(
                cast(asyncio.Task[object], dispatcher_stop)
            )
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        return first_error

    def _schedule_deferred_stop_events(
        self,
        *,
        plan: _TcpServerStopPlan,
        state: _TcpServerStopExecutionState,
        stopped_event: ComponentLifecycleChangedEvent | None,
    ) -> None:
        """Schedule terminal stop publication once active handlers unwind."""
        self._complete_stop_waiter_after_deferred_stop_events(
            stop_waiter=plan.stop_waiter,
            stopping_event=plan.stopping_event,
            stopped_event=stopped_event,
            deferred_close_waiters=state.deferred_close_waiters,
        )
        state.stop_waiter_completion_deferred = True

    def _complete_stop_waiter_after_deferred_closes(
        self,
        stop_waiter: asyncio.Future[None],
        deferred_close_waiters: tuple[asyncio.Future[None], ...],
    ) -> None:
        """Release external stop waiters after deferred close publication."""
        schedule_deferred_stop_completion(
            stop_waiter=stop_waiter,
            complete=partial(wait_for_deferred_closes, deferred_close_waiters),
            clear_waiter=self._clear_stop_waiter_if_current,
            retain_task=self._retain_deferred_stop_completion_task,
        )

    async def _clear_stop_waiter_if_current(self, stop_waiter: asyncio.Future[None] | None) -> None:
        """Clear the shared stop waiter and owner when the caller still owns it."""
        async with self._state_lock:
            if self._stop_waiter is stop_waiter:
                self._stop_waiter = None
                self._stop_owner_task = None

    def _complete_stop_waiter_after_deferred_stop_events(
        self,
        *,
        stop_waiter: asyncio.Future[None] | None,
        stopping_event: ComponentLifecycleChangedEvent | None,
        stopped_event: ComponentLifecycleChangedEvent | None,
        deferred_close_waiters: tuple[asyncio.Future[None], ...],
    ) -> None:
        """Publish terminal stop events after a handler-originated stop unwinds."""
        schedule_deferred_stop_completion(
            stop_waiter=stop_waiter,
            complete=partial(
                complete_deferred_tcp_stop,
                dispatcher=self._event_dispatcher,
                publish_lifecycle_event=self._emit_lifecycle_event,
                stopping_event=stopping_event,
                stopped_event=stopped_event,
                deferred_close_waiters=deferred_close_waiters,
            ),
            clear_waiter=self._clear_stop_waiter_if_current,
            retain_task=self._retain_deferred_stop_completion_task,
        )

    async def _pending_deferred_close_waiters(
        self, connections: tuple[AsyncioTcpConnection, ...]
    ) -> tuple[asyncio.Future[None], ...]:
        """Collect or create deferred close waiters from managed TCP connections."""
        waiters: list[asyncio.Future[None]] = []
        for connection in connections:
            get_waiter = getattr(connection, "_pending_deferred_close_waiter", None)
            if get_waiter is None:
                continue
            waiter = get_waiter()
            if waiter is None and (
                not connection._closed_event_published
                and (
                    self._event_dispatcher.has_active_handler_context(connection.connection_id)
                    or self._event_dispatcher.current_task_inherits_handler_origin_context(
                        connection.connection_id
                    )
                )
            ):
                waiter = await connection._ensure_deferred_close_publication_waiter()
            publisher = getattr(connection, "_deferred_close_publish_task", None)
            if publisher is not None:
                self._retain_deferred_stop_completion_task(publisher)
            if waiter is not None:
                waiters.append(waiter)
        return tuple(waiters)

    async def __aenter__(self) -> AsyncioTcpServer:
        """Start the server and return ``self``."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop the server unconditionally."""
        await self.stop()

    async def wait_until_running(
        self, timeout_seconds: float | None = None, poll_interval_seconds: float = 0.1
    ) -> None:
        """
        Wait until lifecycle reaches ``RUNNING``.

        Raises:
            ValueError: ``poll_interval_seconds`` <= 0.
            ConnectionError: Server has never started or stopped before RUNNING.
            asyncio.TimeoutError: ``timeout_seconds`` elapsed first.
        """
        self._assert_owner_loop()
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0.")
        coro = wait_until_server_running(
            get_lifecycle_state=lambda: self._lifecycle_state,
            get_has_started=lambda: self._has_started,
            get_status_version=lambda: self._status_version,
            status_changed=self._status_changed,
            host=self._settings.host,
            port=self._settings.port,
            poll_interval_seconds=poll_interval_seconds,
        )
        if timeout_seconds is None:
            _ = await cast(Awaitable[object], coro)
            return
        await asyncio.wait_for(coro, timeout=timeout_seconds)

    async def broadcast(self, data: BytesLike) -> None:
        """Send data to all live clients; per-connection failures are best-effort."""
        self._assert_owner_loop()
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("broadcast expects bytes-like data.")
        await broadcast_to_connections(
            connections=tuple(self._connections.values()),
            data=data,
            event_dispatcher=self._event_dispatcher,
            component_id=self._component_id,
            logger=self._logger,
            concurrency_limit=self._settings.broadcast_concurrency_limit,
            send_timeout_seconds=self._settings.broadcast_send_timeout_seconds,
        )

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Initialize one accepted socket into managed connection state."""

        def _next_connection_id() -> str:
            self._connection_sequence += 1
            return self._build_connection_id(
                writer.get_extra_info("peername"), self._connection_sequence
            )

        await handle_accepted_client(
            reader=reader,
            writer=writer,
            state_lock=self._state_lock,
            get_lifecycle_state=lambda: self._lifecycle_state,
            get_connection_id=_next_connection_id,
            connections=self._connections,
            event_dispatcher=self._event_dispatcher,
            max_connections=self._settings.max_connections,
            receive_buffer_size=self._settings.receive_buffer_size,
            idle_timeout_seconds=self._settings.connection_idle_timeout_seconds,
            connection_send_timeout_seconds=self._settings.connection_send_timeout_seconds,
            on_closed_callback=self._on_connection_closed,
            heartbeat_settings=self._settings.heartbeat,
            heartbeat_provider=self._heartbeat_provider,
            heartbeat_senders=self._heartbeat_senders,
            component_id=self._component_id,
            logger=self._logger,
        )

    async def _start_heartbeat_if_needed(self, connection: AsyncioTcpConnection) -> None:
        """Create and register a heartbeat sender for ``connection`` when configured."""
        await start_server_heartbeat_if_needed(
            connection=connection,
            heartbeat_settings=self._settings.heartbeat,
            heartbeat_provider=self._heartbeat_provider,
            event_dispatcher=self._event_dispatcher,
            state_lock=self._state_lock,
            get_lifecycle_state=lambda: self._lifecycle_state,
            connections=self._connections,
            heartbeat_senders=self._heartbeat_senders,
            logger=self._logger,
        )

    async def _on_connection_closed(self, connection: AsyncioTcpConnection) -> None:
        """Remove closed connection state and stop its heartbeat sender, if any."""
        async with self._state_lock:
            sender = self._heartbeat_senders.pop(connection.connection_id, None)
            self._connections.pop(connection.connection_id, None)
        if sender is not None:
            await sender.stop()

    def _apply_lifecycle_state(
        self, next_state: ComponentLifecycleState
    ) -> ComponentLifecycleChangedEvent | None:
        """Apply one lifecycle transition and return the corresponding event, if any."""
        return self._lifecycle_publisher.apply(next_state)

    async def _emit_lifecycle_event(self, event: ComponentLifecycleChangedEvent | None) -> None:
        """Emit a lifecycle event when the transition publisher produced one."""
        await emit_lifecycle_event(dispatcher=self._event_dispatcher, event=event)

    async def _set_lifecycle_state(self, next_state: ComponentLifecycleState) -> None:
        """Convenience helper that applies and emits a lifecycle transition."""
        event = self._apply_lifecycle_state(next_state)
        await self._emit_lifecycle_event(event)

    async def _rollback_failed_startup(self, server: asyncio.AbstractServer | None = None) -> None:
        """Return startup-owned resources to STOPPED after lifecycle publication fails."""
        async with self._state_lock:
            owned_server = self._server
            self._server = None
            if self._lifecycle_state == ComponentLifecycleState.RUNNING:
                self._apply_lifecycle_state(ComponentLifecycleState.STOPPING)
                self._apply_lifecycle_state(ComponentLifecycleState.STOPPED)
            elif self._lifecycle_state == ComponentLifecycleState.STARTING:
                self._apply_lifecycle_state(ComponentLifecycleState.STOPPED)
            self._notify_status_changed()
        for server_to_close in (server, owned_server):
            if server_to_close is not None:
                server_to_close.close()
                with contextlib.suppress(Exception):
                    await server_to_close.wait_closed()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self._event_dispatcher.stop()

    async def _stop_dispatcher_during_startup_rollback(self) -> None:
        """
        Stop dispatcher cleanup before propagating startup cancellation.

        The startup task owns dispatcher cleanup once it has published STARTING.
        If the caller cancels again while rollback is already stopping the
        dispatcher, cleanup must still converge before cancellation is re-raised.
        """
        stop_task = asyncio.create_task(
            self._event_dispatcher.stop(),
            name=f"{self._component_id}-startup-rollback-dispatcher-stop",
        )
        try:
            await asyncio.shield(stop_task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(stop_task)
            raise

    def _build_connection_id(self, peer_info: object, sequence: int) -> str:
        """Build the stable per-connection identifier used by server-side events."""
        return tcp_server_connection_id(peer_info, sequence)

    def _create_listening_socket(self) -> socket.socket:
        """Create and bind the server listening socket with the configured bind policy."""
        last_error: OSError | None = None
        addrinfo_list = socket.getaddrinfo(
            self._settings.host,
            self._settings.port,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
            flags=socket.AI_PASSIVE,
        )
        for family, socktype, proto, _canonname, sockaddr in addrinfo_list:
            sock = socket.socket(family, socktype, proto)
            try:
                configure_listener_bind_socket(sock, allow_address_reuse=False)
                if family == socket.AF_INET6:
                    with contextlib.suppress(OSError):
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(sockaddr)
                sock.listen(self._settings.backlog)
                sock.setblocking(False)
                return sock
            except OSError as error:
                last_error = error
                with contextlib.suppress(OSError):
                    sock.close()
        if last_error is not None:
            raise last_error
        raise OSError(
            f"Could not create listening socket for {self._settings.host}:{self._settings.port}."
        )

    def _notify_status_changed(self) -> None:
        """Bump the status version and wake polling/waiting helpers."""
        self._status_version += 1
        self._status_changed.set()
