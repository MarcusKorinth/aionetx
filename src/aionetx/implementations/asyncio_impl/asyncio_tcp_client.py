"""
Asyncio TCP client with explicit supervision and lifecycle publication.

This module owns client-side connect/reconnect orchestration and keeps
connection-level behavior in :class:`AsyncioTcpConnection`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from functools import partial
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import cast

from aionetx.api.component_lifecycle_changed_event import ComponentLifecycleChangedEvent
from aionetx.api.component_lifecycle_state import ComponentLifecycleState
from aionetx.api.connection_protocol import ConnectionProtocol
from aionetx.api.connection_lifecycle import ConnectionState
from aionetx.api.diagnostics import DispatcherRuntimeStats
from aionetx.api.error_policy import ErrorPolicy
from aionetx.api.errors import NetworkRuntimeError
from aionetx.api.heartbeat_provider_protocol import HeartbeatProviderProtocol
from aionetx.api.network_event_handler_protocol import NetworkEventHandlerProtocol
from aionetx.api.tcp_client import TcpClientProtocol, TcpClientSettings
from aionetx.implementations.asyncio_impl._tcp_client_connect import (
    connect_once,
    start_heartbeat_sender,
    stop_heartbeat_sender,
    wait_until_client_connected,
)
from aionetx.implementations.asyncio_impl.asyncio_tcp_connection import AsyncioTcpConnection
from aionetx.implementations.asyncio_impl._tcp_client_runtime import (
    _ClientRuntimeAccessors,
    _ClientRuntimeState,
)
from aionetx.implementations.asyncio_impl._tcp_client_stop_state import (
    TcpClientStopExecutionState as _TcpClientStopExecutionState,
    TcpClientStopPlan as _TcpClientStopPlan,
    TcpClientStopProvenance as _TcpClientStopProvenance,
)
from aionetx.implementations.asyncio_impl.identifier_utils import (
    tcp_client_component_id,
)
from aionetx.implementations.asyncio_impl.event_dispatcher import AsyncioEventDispatcher
from aionetx.implementations.asyncio_impl.lifecycle_internal import (
    LifecycleRole,
    LifecycleTransitionPublisher,
    emit_lifecycle_event,
)
from aionetx.implementations.asyncio_impl._deferred_stop_completion import (
    complete_deferred_tcp_stop,
    publish_stop_event,
    schedule_deferred_stop_completion,
    wait_for_deferred_closes,
)
from aionetx.implementations.asyncio_impl.runtime_utils import (
    ReconnectBackoff,
    assert_running_on_owner_loop,
    await_future_completion_preserving_cancellation,
    await_task_completion_preserving_cancellation,
    validate_heartbeat_provider,
)
from aionetx.implementations.asyncio_impl.tcp_client_supervision import (
    TcpClientConnectionSupervisor,
)

logger = logging.getLogger(__name__)


class AsyncioTcpClient(_ClientRuntimeAccessors, TcpClientProtocol):
    """
    Managed asyncio TCP client with optional reconnect and heartbeats.

    The client owns component lifecycle state and supervision. Individual
    socket read/write behavior remains in :class:`AsyncioTcpConnection`.
    """

    def __init__(
        self,
        settings: TcpClientSettings,
        event_handler: NetworkEventHandlerProtocol,
        heartbeat_provider: HeartbeatProviderProtocol | None = None,
        connection_opener: Callable[
            ..., Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
        ]
        | None = None,
    ) -> None:
        settings.validate()
        validate_heartbeat_provider(
            heartbeat_settings=settings.heartbeat,
            heartbeat_provider=heartbeat_provider,
        )
        self._settings = settings
        self._heartbeat_provider = heartbeat_provider
        # Seam for deterministic tests and explicit connect-attempt control.
        self._connection_opener = connection_opener or asyncio.open_connection
        self._runtime = _ClientRuntimeState()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._state_lock = asyncio.Lock()
        self._stop_waiter: asyncio.Future[None] | None = None
        self._stop_owner_task: asyncio.Task[object] | None = None
        self._deferred_stop_completion_tasks: set[asyncio.Task[None]] = set()
        self._lifecycle_state = ComponentLifecycleState.STOPPED
        self._backoff = ReconnectBackoff(settings.reconnect)
        self._status_changed = asyncio.Event()
        self._runtime.connection_closed_event.set()
        self._connection_supervisor = TcpClientConnectionSupervisor(self)
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._component_id = tcp_client_component_id(settings.host, settings.port)
        self._logger = logging.LoggerAdapter(
            logger, {"component": "tcp_client", "host": settings.host, "port": settings.port}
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
            role=LifecycleRole.TCP_CLIENT,
            get_state=lambda: self._lifecycle_state,
            set_state=lambda state: setattr(self, "_lifecycle_state", state),
            on_state_applied=self._on_lifecycle_state_applied,
        )

    @property
    def connection(self) -> ConnectionProtocol | None:
        """
        Return the current live connection when connected.

        Returns:
            ConnectionProtocol | None: Active connection object, or ``None``
            when no connected session is currently available.
        """
        if self._connection is None or self._connection.state == ConnectionState.CLOSED:
            return None
        return self._connection

    @property
    def lifecycle_state(self) -> ComponentLifecycleState:
        """Current component lifecycle state exposed by the managed client."""
        return self._lifecycle_state

    def __repr__(self) -> str:
        return (
            f"AsyncioTcpClient("
            f"host={self._settings.host!r}, "
            f"port={self._settings.port!r}, "
            f"state={self._lifecycle_state.value!r})"
        )

    @property
    def dispatcher_runtime_stats(self) -> DispatcherRuntimeStats:
        """Dispatcher operational snapshot for runtime diagnostics."""
        return self._event_dispatcher.runtime_stats

    def _assert_owner_loop(self) -> None:
        """
        Raise RuntimeError if called outside the owner event loop.

        Also pins ``_owner_loop`` on first call so all subsequent guard checks
        use the same loop identity drawn from ``runtime_utils.asyncio`` - not
        from a potentially test-patched module-level asyncio import.
        """
        self._owner_loop = assert_running_on_owner_loop(
            class_name=type(self).__name__, owner_loop=self._owner_loop
        )

    async def start(self) -> None:
        """Start lifecycle supervision and begin connect attempts."""
        self._assert_owner_loop()
        self._logger.debug("Starting TCP client.")
        starting_event: ComponentLifecycleChangedEvent | None = None
        running_event: ComponentLifecycleChangedEvent | None = None
        stop_waiter: asyncio.Future[None] | None = None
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
                supervisor_to_join = None
                if stop_waiter is None:
                    if self._lifecycle_state in (
                        ComponentLifecycleState.STARTING,
                        ComponentLifecycleState.RUNNING,
                    ):
                        self._logger.debug("TCP client start called while already running.")
                        return
                    supervisor_to_join = self._supervisor_task
                    if supervisor_to_join is not None and supervisor_to_join.done():
                        if not supervisor_to_join.cancelled():
                            supervisor_to_join.result()
                        self._supervisor_task = None
                        supervisor_to_join = None
                    if supervisor_to_join is None:
                        if self._lifecycle_state == ComponentLifecycleState.STOPPING:
                            raise NetworkRuntimeError(
                                "Cannot start TCP client while shutdown is in progress."
                            )
                        self._last_connect_error = None
                        self._has_started = True
                        await self._event_dispatcher.start()
                        starting_event = self._apply_lifecycle_state(
                            ComponentLifecycleState.STARTING
                        )
                        break
                if (
                    self._current_stop_is_handler_originated()
                    or stop_waiter is asyncio.current_task()
                    or self._stop_owner_task is asyncio.current_task()
                    or supervisor_to_join is asyncio.current_task()
                ):
                    raise NetworkRuntimeError(
                        "Cannot start TCP client from its active shutdown path."
                    )
            if stop_waiter is not None:
                await asyncio.shield(stop_waiter)
            elif supervisor_to_join is not None:
                caller = asyncio.current_task()
                initial_cancellations = caller.cancelling() if caller is not None else 0
                try:
                    await asyncio.shield(supervisor_to_join)
                except asyncio.CancelledError:
                    if not supervisor_to_join.cancelled() or (
                        caller is not None and caller.cancelling() > initial_cancellations
                    ):
                        raise
        try:
            if starting_event is not None:
                await self._event_dispatcher.emit_and_wait(
                    starting_event, drop_on_backpressure=False
                )
        except (Exception, asyncio.CancelledError):
            await self._rollback_failed_startup()
            raise
        async with self._state_lock:
            state_after_starting: ComponentLifecycleState = self._lifecycle_state
            if state_after_starting != ComponentLifecycleState.STARTING:
                stop_waiter = self._stop_waiter
            else:
                self._supervisor_task = asyncio.create_task(
                    self._supervise(), name="tcp-client-supervisor"
                )
                running_event = self._apply_lifecycle_state(ComponentLifecycleState.RUNNING)
        if stop_waiter is not None:
            await asyncio.shield(stop_waiter)
        if running_event is None:
            return
        try:
            await self._emit_lifecycle_event(running_event)
        except (Exception, asyncio.CancelledError):
            await self._rollback_failed_startup()
            raise

    async def stop(self) -> None:
        """Stop supervision, close active resources, and publish STOPPED."""
        self._assert_owner_loop()
        self._logger.debug("Stopping TCP client.")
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

        stop_state = _TcpClientStopExecutionState()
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
        self._logger.debug("TCP client stopped.")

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

    async def _plan_stop(self) -> _TcpClientStopPlan:
        """Resolve stop ownership, lifecycle transition, and supervisor handling."""
        plan = _TcpClientStopPlan()
        current_task = asyncio.current_task()
        async with self._state_lock:
            if self._stop_waiter is not None:
                if current_task is self._stop_owner_task:
                    # Inline STOPPING handlers can re-enter stop() from the
                    # owner task; waiting on the owner waiter would deadlock.
                    return plan
                plan.stop_waiter = self._stop_waiter
                return plan
            if self._is_fully_stopped_locked():
                return plan

            # Publish the shared waiter before slow teardown so overlapping
            # stop callers join this stop path instead of planning another.
            loop = current_task.get_loop() if current_task is not None else asyncio.get_event_loop()
            plan.stop_waiter = loop.create_future()
            plan.owns_stop = True
            self._stop_waiter = plan.stop_waiter
            self._stop_owner_task = current_task

            if self._lifecycle_state in (
                ComponentLifecycleState.STOPPING,
                ComponentLifecycleState.STOPPED,
            ):
                self._add_existing_supervisor_to_stop_plan(plan, current_task)
                plan.should_stop_dispatcher = self._event_dispatcher.is_running
                return plan

            plan.stopping_event = self._apply_lifecycle_state(ComponentLifecycleState.STOPPING)
            plan.supervisor_task = self._supervisor_task
            self._supervisor_task = None
            connection = self._connection
            connection_startup_in_progress = self._starting_connection is not None or (
                connection is not None and connection._opening_event_task is not None
            )
            plan.stop_called_from_supervisor = (
                plan.supervisor_task is not None and current_task is plan.supervisor_task
            )
            handler_originated_stop = self._current_stop_is_handler_originated()
            plan.should_stop_dispatcher = True
            plan.skip_await_supervisor = plan.supervisor_task is not None and (
                plan.stop_called_from_supervisor
                or (current_task is not None and self._event_dispatcher.current_task_is_worker())
                or (current_task is not None and handler_originated_stop)
            )
            plan.cancel_supervisor_after_local_cleanup = (
                plan.supervisor_task is not None
                and plan.skip_await_supervisor
                and not plan.stop_called_from_supervisor
                and not connection_startup_in_progress
            )
        return plan

    def _add_existing_supervisor_to_stop_plan(
        self,
        plan: _TcpClientStopPlan,
        current_task: asyncio.Task[object] | None,
    ) -> None:
        """Attach an already-running supervisor to a STOPPING/STOPPED stop plan."""
        plan.supervisor_task = self._supervisor_task
        if plan.supervisor_task is not None and plan.supervisor_task.done():
            self._supervisor_task = None
            plan.supervisor_task = None
        else:
            plan.await_supervisor_completion_only = (
                plan.supervisor_task is not None and plan.supervisor_task is not current_task
            )

    def _is_fully_stopped_locked(self) -> bool:
        """Return whether runtime state already represents a fully stopped client."""
        return (
            self._lifecycle_state == ComponentLifecycleState.STOPPED
            and self._supervisor_task is None
            and self._heartbeat_sender is None
            and self._connection is None
            and self._closing_connection is None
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

    def _capture_stop_provenance(self) -> _TcpClientStopProvenance:
        """Capture handler-origin facts for the current stop caller."""
        handler_originated = self._current_stop_is_handler_originated()
        active_inline_handler = (
            not handler_originated
            and self._event_dispatcher.has_active_handler_context()
            and self._event_dispatcher.current_task_would_deliver_inline()
        )
        return _TcpClientStopProvenance(
            handler_originated=handler_originated,
            active_inline_handler=active_inline_handler,
        )

    async def _execute_owned_stop(
        self,
        *,
        plan: _TcpClientStopPlan,
        provenance: _TcpClientStopProvenance,
        state: _TcpClientStopExecutionState,
    ) -> None:
        """Run the owned TCP client stop path described by ``plan``."""
        first_error: BaseException | None = None
        if not provenance.defers_terminal_events:
            try:
                await self._emit_stop_lifecycle_event(plan.stopping_event)
            except asyncio.CancelledError:
                state.raise_cancel_after_stop_waiter = True
            except Exception as error:
                first_error = error
        first_error = await self._await_or_cancel_supervisor(
            plan=plan, state=state, first_error=first_error
        )
        first_error = await self._teardown_client_stop_resources(
            plan=plan, state=state, first_error=first_error
        )
        stopped_event: ComponentLifecycleChangedEvent | None = None
        if plan.should_stop_dispatcher:
            async with self._state_lock:
                if self._lifecycle_state == ComponentLifecycleState.STOPPING:
                    stopped_event = self._apply_lifecycle_state(ComponentLifecycleState.STOPPED)
            first_error = await self._finish_stop_with_dispatcher(
                plan=plan,
                provenance=provenance,
                state=state,
                stopped_event=stopped_event,
                first_error=first_error,
            )
        elif provenance.defers_terminal_events and first_error is None:
            self._schedule_deferred_stop_events(
                plan=plan,
                state=state,
                stopped_event=None,
                stop_dispatcher=False,
            )
        if first_error is not None:
            raise first_error

    async def _await_or_cancel_supervisor(
        self,
        *,
        plan: _TcpClientStopPlan,
        state: _TcpClientStopExecutionState,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Cancel or await the supervisor according to the stop plan."""
        supervisor_task = plan.supervisor_task
        try:
            if supervisor_task is not None and not plan.skip_await_supervisor:
                try:
                    if not plan.await_supervisor_completion_only:
                        supervisor_task.cancel()
                    await await_task_completion_preserving_cancellation(
                        cast(asyncio.Task[object], supervisor_task)
                    )
                finally:
                    if self._supervisor_task is supervisor_task:
                        self._supervisor_task = None
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                return error
        return first_error

    async def _teardown_client_stop_resources(
        self,
        *,
        plan: _TcpClientStopPlan,
        state: _TcpClientStopExecutionState,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Stop heartbeat and close the current client connection."""
        try:
            # A cancelled supervisor wait must not skip local resource cleanup.
            # Preserve the first error, finish teardown, then re-raise below.
            await self._stop_heartbeat_sender()
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        try:
            state.deferred_close_waiters = await self._close_current_connection()
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        try:
            if plan.cancel_supervisor_after_local_cleanup and plan.supervisor_task is not None:
                plan.supervisor_task.cancel()
        except asyncio.CancelledError:
            state.raise_cancel_after_stop_waiter = True
        except Exception as error:
            if first_error is None:
                first_error = error
        return first_error

    async def _finish_stop_with_dispatcher(
        self,
        *,
        plan: _TcpClientStopPlan,
        provenance: _TcpClientStopProvenance,
        state: _TcpClientStopExecutionState,
        stopped_event: ComponentLifecycleChangedEvent | None,
        first_error: BaseException | None,
    ) -> BaseException | None:
        """Publish terminal stop events and stop the dispatcher when required."""
        if provenance.defers_terminal_events:
            if first_error is None:
                try:
                    await self._event_dispatcher.stop_from_handler_origin()
                except asyncio.CancelledError:
                    state.raise_cancel_after_stop_waiter = True
                except Exception as error:
                    first_error = error
            if first_error is None:
                self._schedule_deferred_stop_events(
                    plan=plan,
                    state=state,
                    stopped_event=stopped_event,
                    stop_dispatcher=True,
                )
                return None
            return first_error

        if first_error is None:
            try:
                await self._emit_stop_lifecycle_event(stopped_event)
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
        plan: _TcpClientStopPlan,
        state: _TcpClientStopExecutionState,
        stopped_event: ComponentLifecycleChangedEvent | None,
        stop_dispatcher: bool,
    ) -> None:
        """Schedule terminal stop publication once active handlers unwind."""
        current_task = asyncio.current_task()
        self._complete_stop_waiter_after_deferred_stop_events(
            stop_waiter=plan.stop_waiter,
            stopping_event=plan.stopping_event,
            stopped_event=stopped_event,
            deferred_close_waiters=state.deferred_close_waiters,
            supervisor_task=(
                cast(asyncio.Task[object], plan.supervisor_task)
                if plan.supervisor_task is not None and plan.supervisor_task is not current_task
                else None
            ),
            stop_dispatcher=stop_dispatcher,
        )
        state.stop_waiter_completion_deferred = True

    async def __aenter__(self) -> AsyncioTcpClient:
        """Start the client and return ``self``."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop the client unconditionally."""
        await self.stop()

    async def wait_until_connected(
        self, timeout_seconds: float | None = None, poll_interval_seconds: float = 0.1
    ) -> ConnectionProtocol:
        """
        Wait for an active connected connection.

        Raises:
            ValueError: If ``poll_interval_seconds`` is less than or equal to zero.
            ConnectionError: If the client has never started or stops before a
                connection is available. A recorded connect failure is chained.
            asyncio.TimeoutError: If ``timeout_seconds`` elapses first.
        """
        self._assert_owner_loop()
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0.")
        coro = wait_until_client_connected(
            get_connection=lambda: self.connection,
            get_lifecycle_state=lambda: self._lifecycle_state,
            get_has_started=lambda: self._has_started,
            get_last_connect_error=lambda: self._last_connect_error,
            get_reconnect_enabled=lambda: self._settings.reconnect.enabled,
            get_status_version=lambda: self._status_version,
            status_changed=self._status_changed,
            host=self._settings.host,
            port=self._settings.port,
            poll_interval_seconds=poll_interval_seconds,
        )
        if timeout_seconds is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout_seconds)

    async def _supervise(self) -> None:
        """Delegate the connect/reconnect loop to the supervision helper."""
        await self._connection_supervisor.run()

    async def _rollback_failed_startup(self) -> None:
        """Clean up startup-owned resources after lifecycle publication fails."""
        async with self._state_lock:
            supervisor_task = self._supervisor_task
            self._supervisor_task = None
            if self._lifecycle_state == ComponentLifecycleState.RUNNING:
                self._apply_lifecycle_state(ComponentLifecycleState.STOPPING)
                self._apply_lifecycle_state(ComponentLifecycleState.STOPPED)
            elif self._lifecycle_state == ComponentLifecycleState.STARTING:
                self._apply_lifecycle_state(ComponentLifecycleState.STOPPED)
        if supervisor_task is not None:
            supervisor_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                _ = await cast(Awaitable[object], supervisor_task)
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self._stop_heartbeat_sender()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self._close_current_connection()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self._event_dispatcher.stop()

    async def _connect_once(self) -> None:
        """Open one TCP session and attach connection-level event handling."""
        connection = await connect_once(
            settings=self._settings,
            connection_opener=self._connection_opener,
            event_dispatcher=self._event_dispatcher,
            on_closed_callback=self._on_connection_closed,
            logger=self._logger,
            component_id=self._component_id,
            on_connection_created=self._track_starting_connection,
            on_connection_ready=self._attach_starting_connection,
        )
        if self._starting_connection is connection:
            self._starting_connection = None
        if self._connection is connection:
            if (
                self._lifecycle_state == ComponentLifecycleState.RUNNING
                and connection.state == ConnectionState.CONNECTED
            ):
                await self._start_heartbeat_sender(connection)
            return
        if (
            self._lifecycle_state != ComponentLifecycleState.RUNNING
            or connection.state == ConnectionState.CLOSED
        ):
            if self._connection is connection:
                self._connection = None
            if connection.state != ConnectionState.CLOSED:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await connection.close()
            self._connection_closed_event.set()
            self._notify_status_changed()
            return
        self._connection = connection
        self._connection_closed_event.clear()
        self._notify_status_changed()
        await self._start_heartbeat_sender(connection)

    def _track_starting_connection(self, connection: AsyncioTcpConnection) -> None:
        """Retain a just-created connection so stop() can close it during opened publication."""
        self._starting_connection = connection

    async def _attach_starting_connection(self, connection: AsyncioTcpConnection) -> None:
        """Attach a connected socket before opened-event publication."""
        if (
            self._lifecycle_state != ComponentLifecycleState.RUNNING
            or connection.state != ConnectionState.CONNECTED
        ):
            if self._starting_connection is connection:
                self._starting_connection = None
            return
        self._connection = connection
        if self._starting_connection is connection:
            self._starting_connection = None
        self._connection_closed_event.clear()
        self._notify_status_changed()

    async def _start_heartbeat_sender(self, connection: AsyncioTcpConnection) -> None:
        """Create and retain the optional heartbeat sender bound to ``connection``."""
        self._heartbeat_sender = await start_heartbeat_sender(
            connection=connection,
            settings=self._settings,
            heartbeat_provider=self._heartbeat_provider,
            event_dispatcher=self._event_dispatcher,
            logger=self._logger,
        )

    async def _stop_heartbeat_sender(self) -> None:
        """Stop and detach the current heartbeat sender, if one exists."""
        sender = self._heartbeat_sender
        self._heartbeat_sender = None
        await stop_heartbeat_sender(sender=sender, logger=self._logger)

    async def _close_current_connection(self) -> tuple[asyncio.Future[None], ...]:
        """Close tracked connections, including detached pending terminal publication."""
        connection = self._connection
        starting_connection = self._starting_connection
        closing_connection = self._closing_connection
        self._starting_connection = None
        close_targets: list[AsyncioTcpConnection] = []
        deferred_close_waiters: list[asyncio.Future[None]] = []
        for candidate in (starting_connection, connection, closing_connection):
            if (
                candidate is not None
                and not candidate._closed_event_published
                and candidate not in close_targets
            ):
                close_targets.append(candidate)
        try:
            for target in close_targets:
                await target.close()
                waiter = target._pending_deferred_close_waiter()
                if waiter is None and (
                    not target._closed_event_published
                    and (
                        self._event_dispatcher.has_active_handler_context(target.connection_id)
                        or self._event_dispatcher.current_task_inherits_handler_origin_context(
                            target.connection_id
                        )
                    )
                ):
                    waiter = await target._ensure_deferred_close_publication_waiter()
                publisher = target._deferred_close_publish_task
                if publisher is not None:
                    self._retain_deferred_stop_completion_task(publisher)
                if waiter is not None:
                    deferred_close_waiters.append(waiter)

                    def release_after_publication(
                        _waiter: asyncio.Future[None],
                        target_connection: AsyncioTcpConnection = target,
                    ) -> None:
                        self._release_closed_connection(target_connection)

                    waiter.add_done_callback(release_after_publication)
        finally:
            if self._connection is connection or self._connection is starting_connection:
                self._connection = None
            for candidate in (starting_connection, connection, closing_connection):
                if candidate is not None:
                    self._release_closed_connection(candidate)
            self._connection_closed_event.set()
            self._notify_status_changed()
        return tuple(deferred_close_waiters)

    def _release_closed_connection(self, connection: AsyncioTcpConnection) -> None:
        """Release a detached connection after close publication succeeded."""
        if self._closing_connection is connection and connection._closed_event_published:
            self._closing_connection = None

    def _complete_stop_waiter_after_deferred_stop_events(
        self,
        *,
        stop_waiter: asyncio.Future[None] | None,
        stopping_event: ComponentLifecycleChangedEvent | None,
        stopped_event: ComponentLifecycleChangedEvent | None,
        deferred_close_waiters: tuple[asyncio.Future[None], ...],
        supervisor_task: asyncio.Task[object] | None,
        stop_dispatcher: bool,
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
                supervisor_task=supervisor_task,
                stop_dispatcher=stop_dispatcher,
            ),
            clear_waiter=self._clear_stop_waiter_if_current,
            retain_task=self._retain_deferred_stop_completion_task,
        )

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

    async def _on_connection_closed(self, connection: AsyncioTcpConnection) -> None:
        """Detach the closed connection, notify waiters, and stop heartbeats."""
        self._closing_connection = connection
        if self._connection is connection:
            self._connection = None
            if self._lifecycle_state != ComponentLifecycleState.STOPPING:
                self._connection_closed_event.set()
                self._notify_status_changed()
        await self._stop_heartbeat_sender()

    def _on_lifecycle_state_applied(self, target: ComponentLifecycleState) -> None:
        """Mirror published lifecycle state into runtime flags and wait conditions."""
        self._running = target in (
            ComponentLifecycleState.STARTING,
            ComponentLifecycleState.RUNNING,
        )
        self._notify_status_changed()

    def _apply_lifecycle_state(
        self, target: ComponentLifecycleState
    ) -> ComponentLifecycleChangedEvent | None:
        """Apply one lifecycle transition and return the corresponding event, if any."""
        return self._lifecycle_publisher.apply(target)

    async def _emit_lifecycle_event(self, event: ComponentLifecycleChangedEvent | None) -> None:
        """Emit a lifecycle event when the transition publisher produced one."""
        await emit_lifecycle_event(dispatcher=self._event_dispatcher, event=event)

    async def _emit_stop_lifecycle_event(
        self, event: ComponentLifecycleChangedEvent | None
    ) -> None:
        """Preserve queued stop publication while retaining inline cancellation."""
        await publish_stop_event(self._event_dispatcher, self._emit_lifecycle_event(event))

    async def _transition_lifecycle_state(self, target: ComponentLifecycleState) -> None:
        """Convenience helper that applies and emits a lifecycle transition."""
        event = self._apply_lifecycle_state(target)
        await self._emit_lifecycle_event(event)

    def _resolve_error_policy(self) -> ErrorPolicy:
        """Resolve the effective error policy after considering reconnect settings."""
        if self._settings.error_policy is not None:
            return self._settings.error_policy
        return ErrorPolicy.RETRY if self._settings.reconnect.enabled else ErrorPolicy.FAIL_FAST

    def _notify_status_changed(self) -> None:
        """Bump the status version and wake polling/waiting helpers."""
        self._status_version += 1
        self._status_changed.set()
