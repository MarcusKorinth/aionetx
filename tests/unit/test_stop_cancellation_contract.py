"""Shared shutdown, cancellation, and restart coordination contracts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import socket

import pytest

from aionetx.api.component_lifecycle_changed_event import ComponentLifecycleChangedEvent
from aionetx.api.component_lifecycle_state import ComponentLifecycleState
from aionetx.api.bytes_received_event import BytesReceivedEvent
from aionetx.api.connection_events import ConnectionClosedEvent, ConnectionOpenedEvent
from aionetx.api.connection_lifecycle import ConnectionRole
from aionetx.api.connection_metadata import ConnectionMetadata
from aionetx.api.event_delivery_settings import EventDeliverySettings, EventDispatchMode
from aionetx.api.errors import NetworkRuntimeError
from aionetx.api.multicast_receiver_settings import MulticastReceiverSettings
from aionetx.api.tcp_client import TcpClientSettings
from aionetx.api.tcp_server import TcpServerSettings
from aionetx.api.udp import UdpReceiverSettings
from aionetx.implementations.asyncio_impl.asyncio_multicast_receiver import (
    AsyncioMulticastReceiver,
)
from aionetx.implementations.asyncio_impl.asyncio_tcp_client import AsyncioTcpClient
from aionetx.implementations.asyncio_impl.asyncio_tcp_server import AsyncioTcpServer
from aionetx.implementations.asyncio_impl.asyncio_udp_receiver import AsyncioUdpReceiver


pytestmark = pytest.mark.behavior_critical
ROLES = ["tcp_client", "tcp_server", "udp_receiver", "multicast_receiver"]
MODES = [EventDispatchMode.INLINE, EventDispatchMode.BACKGROUND]


class _Handler:
    def __init__(self, *, block_stopping: bool = False) -> None:
        self.events: list[object] = []
        self.block_stopping = block_stopping
        self.stopping_started = asyncio.Event()
        self.release_stopping = asyncio.Event()

    async def on_event(self, event) -> None:
        self.events.append(event)
        if (
            self.block_stopping
            and isinstance(event, ComponentLifecycleChangedEvent)
            and event.current == ComponentLifecycleState.STOPPING
        ):
            self.stopping_started.set()
            await self.release_stopping.wait()


class _Socket:
    def close(self) -> None:
        pass


@asynccontextmanager
async def _component(role, mode, handler, monkeypatch, unused_tcp_port, *, max_pending_events=1024):
    delivery = EventDeliverySettings(dispatch_mode=mode, max_pending_events=max_pending_events)
    peer_tasks: set[asyncio.Task] = set()
    listener = None

    if role == "tcp_client":

        async def hold_peer(reader, writer):
            task = asyncio.current_task()
            peer_tasks.add(task)
            try:
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                peer_tasks.discard(task)

        listener = await asyncio.start_server(hold_peer, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        component = AsyncioTcpClient(
            TcpClientSettings(host="127.0.0.1", port=port, event_delivery=delivery), handler
        )
    elif role == "tcp_server":
        component = AsyncioTcpServer(
            TcpServerSettings(
                host="127.0.0.1", port=unused_tcp_port, max_connections=4, event_delivery=delivery
            ),
            handler,
        )
    elif role == "udp_receiver":
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        component = AsyncioUdpReceiver(
            UdpReceiverSettings(host="127.0.0.1", port=port, event_delivery=delivery), handler
        )
    else:
        component = AsyncioMulticastReceiver(
            MulticastReceiverSettings(group_ip="239.255.0.1", port=20001, event_delivery=delivery),
            handler,
        )

        async def start_without_membership():
            if await component._begin_startup():
                await component._complete_startup(
                    sock=_Socket(),
                    metadata=ConnectionMetadata(
                        connection_id=component._connection_id,
                        role=ConnectionRole.MULTICAST_RECEIVER,
                        local_host="0.0.0.0",
                        local_port=20001,
                    ),
                    receive_buffer_size=1024,
                )

        async def receive_until_cancelled(*args):
            await asyncio.Future()

        monkeypatch.setattr(component, "start", start_without_membership)
        monkeypatch.setattr(component, "_recv_nonblocking", receive_until_cancelled)
        monkeypatch.setattr(component, "_cleanup_socket", lambda sock: None)

    try:
        yield component
    finally:
        handler.release_stopping.set()
        await component.stop()
        if listener is not None:
            listener.close()
            await listener.wait_closed()
        if peer_tasks:
            await asyncio.gather(*peer_tasks)


def _assert_terminal_events(component, handler, role):
    assert component.lifecycle_state == ComponentLifecycleState.STOPPED
    assert not component._event_dispatcher.is_running
    assert [
        event.current
        for event in handler.events
        if isinstance(event, ComponentLifecycleChangedEvent)
    ] == [
        ComponentLifecycleState.STARTING,
        ComponentLifecycleState.RUNNING,
        ComponentLifecycleState.STOPPING,
        ComponentLifecycleState.STOPPED,
    ]
    if role in ("udp_receiver", "multicast_receiver", "tcp_client"):
        closed_events = [
            event for event in handler.events if isinstance(event, ConnectionClosedEvent)
        ]
        assert len(closed_events) == 1
        stopped_event = next(
            event
            for event in handler.events
            if isinstance(event, ComponentLifecycleChangedEvent)
            and event.current == ComponentLifecycleState.STOPPED
        )
        assert handler.events.index(closed_events[0]) < handler.events.index(stopped_event)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", MODES)
async def test_context_manager_cancellation_preserves_terminal_events(
    role, mode, monkeypatch, unused_tcp_port
):
    handler = _Handler()
    entered = asyncio.Event()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:

        async def run_component():
            async with component:
                if role == "tcp_client":
                    await component.wait_until_connected(timeout_seconds=1.0)
                entered.set()
                await asyncio.Future()

        task = asyncio.create_task(run_component())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        _assert_terminal_events(component, handler, role)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", MODES)
async def test_cancelled_stop_owner_does_not_cancel_overlapping_caller(
    role, mode, monkeypatch, unused_tcp_port
):
    handler = _Handler(block_stopping=True)
    waiter_started = asyncio.Event()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:
        await component.start()
        if role == "tcp_client":
            await component.wait_until_connected(timeout_seconds=1.0)
        owner = asyncio.create_task(component.stop())
        await asyncio.wait_for(handler.stopping_started.wait(), timeout=1.0)

        async def join_stop():
            waiter_started.set()
            await component.stop()

        waiter = asyncio.create_task(join_stop())
        await asyncio.wait_for(waiter_started.wait(), timeout=1.0)
        owner.cancel()
        handler.release_stopping.set()
        results = await asyncio.wait_for(
            asyncio.gather(owner, waiter, return_exceptions=True), timeout=1.0
        )
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is None
        _assert_terminal_events(component, handler, role)


async def test_cancellation_while_terminal_event_waits_for_queue_space(
    monkeypatch, unused_tcp_port
):
    handler = _Handler(block_stopping=True)
    listener_closing = asyncio.Event()
    release_listener = asyncio.Event()
    stopped_enqueue_started = asyncio.Event()
    async with _component(
        "tcp_server",
        EventDispatchMode.BACKGROUND,
        handler,
        monkeypatch,
        unused_tcp_port,
        max_pending_events=1,
    ) as component:
        await component.start()
        listener = component._server
        wait_closed = listener.wait_closed

        async def hold_listener_close():
            listener_closing.set()
            await release_listener.wait()
            await wait_closed()

        enqueue = component._event_dispatcher._enqueue

        async def observe_enqueue(queued_event):
            event = queued_event.event
            if (
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current == ComponentLifecycleState.STOPPED
            ):
                stopped_enqueue_started.set()
            return await enqueue(queued_event)

        monkeypatch.setattr(listener, "wait_closed", hold_listener_close)
        monkeypatch.setattr(component._event_dispatcher, "_enqueue", observe_enqueue)
        owner = asyncio.create_task(component.stop())
        await asyncio.wait_for(listener_closing.wait(), timeout=1.0)
        await asyncio.wait_for(handler.stopping_started.wait(), timeout=1.0)
        await component._event_dispatcher.emit(BytesReceivedEvent(resource_id="queued", data=b""))
        release_listener.set()
        await asyncio.wait_for(stopped_enqueue_started.wait(), timeout=1.0)
        owner.cancel()
        handler.release_stopping.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, timeout=1.0)
        _assert_terminal_events(component, handler, "tcp_server")


@pytest.mark.parametrize("role", ROLES)
async def test_repeated_stop_owner_cancellation_waits_for_dispatcher(
    role, monkeypatch, unused_tcp_port
):
    handler = _Handler(block_stopping=True)
    stop_entered = asyncio.Event()
    waiter_started = asyncio.Event()
    async with _component(
        role, EventDispatchMode.BACKGROUND, handler, monkeypatch, unused_tcp_port
    ) as component:
        await component.start()
        if role == "tcp_client":
            await component.wait_until_connected(timeout_seconds=1.0)
        original_stop = component._event_dispatcher.stop

        async def observed_stop():
            stop_entered.set()
            await original_stop()

        monkeypatch.setattr(component._event_dispatcher, "stop", observed_stop)
        owner = asyncio.create_task(component.stop())
        await asyncio.wait_for(stop_entered.wait(), timeout=1.0)
        await asyncio.wait_for(handler.stopping_started.wait(), timeout=1.0)

        async def join_stop():
            waiter_started.set()
            await component.stop()

        waiter = asyncio.create_task(join_stop())
        await asyncio.wait_for(waiter_started.wait(), timeout=1.0)
        for _ in range(2):
            owner.cancel()
            checkpoint = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
            await checkpoint
        assert not owner.done()
        assert not waiter.done()
        handler.release_stopping.set()
        results = await asyncio.wait_for(
            asyncio.gather(owner, waiter, return_exceptions=True), timeout=1.0
        )
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is None
        _assert_terminal_events(component, handler, role)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", MODES)
async def test_starting_handler_cancellation_follows_dispatch_mode(
    role, mode, monkeypatch, unused_tcp_port
):
    entered = asyncio.Event()
    release = asyncio.Event()
    handler_cancelled = asyncio.Event()
    handler_finished = asyncio.Event()

    class Handler(_Handler):
        async def on_event(self, event):
            await super().on_event(event)
            if (
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current == ComponentLifecycleState.STARTING
            ):
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    handler_cancelled.set()
                    raise
                finally:
                    handler_finished.set()

    handler = Handler()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:
        starting = asyncio.create_task(component.start())
        try:
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            starting.cancel()
            checkpoint = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
            await checkpoint
            if mode == EventDispatchMode.BACKGROUND:
                assert not starting.done()
                assert not handler_cancelled.is_set()
                assert component.lifecycle_state == ComponentLifecycleState.STARTING
                starting.cancel()
                checkpoint = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
                await checkpoint
                assert not starting.done()
                assert not handler_cancelled.is_set()
            else:
                assert handler_cancelled.is_set()

            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(starting, timeout=1.0)
            assert handler_finished.is_set()
            assert component.lifecycle_state == ComponentLifecycleState.STOPPED
            assert not component._event_dispatcher.is_running
            assert not any(
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current == ComponentLifecycleState.RUNNING
                for event in handler.events
            )
            if role == "tcp_client":
                assert component._supervisor_task is None
                assert component.connection is None
            elif role == "tcp_server":
                assert component._server is None
            else:
                assert component._socket is None
                assert component._task is None
        finally:
            release.set()
            if not starting.done():
                starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)


class _RestartHandler(_Handler):
    def __init__(self) -> None:
        super().__init__(block_stopping=True)
        self.running_count = 0
        self.restarted = asyncio.Event()

    async def on_event(self, event):
        await super().on_event(event)
        if (
            isinstance(event, ComponentLifecycleChangedEvent)
            and event.current == ComponentLifecycleState.RUNNING
        ):
            self.running_count += 1
            if self.running_count == 2:
                self.restarted.set()


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("cleanup_failed", [False, True])
async def test_start_consumes_a_completed_shutdown_waiter(
    role, cleanup_failed, monkeypatch, unused_tcp_port
):
    handler = _Handler()
    async with _component(
        role, EventDispatchMode.BACKGROUND, handler, monkeypatch, unused_tcp_port
    ) as component:
        waiter = asyncio.get_running_loop().create_future()
        error = ValueError("shutdown failed")
        if cleanup_failed:
            waiter.set_exception(error)
        else:
            waiter.set_result(None)
        if role in ("udp_receiver", "multicast_receiver"):
            component._runtime.stop_waiter = waiter
            component._runtime.stop_owner_task = asyncio.current_task()
        else:
            component._stop_waiter = waiter
            if role == "tcp_client":
                component._stop_owner_task = asyncio.current_task()

        if cleanup_failed:
            with pytest.raises(ValueError) as raised:
                await asyncio.wait_for(component.start(), timeout=1.0)
            assert raised.value is error
            assert component.lifecycle_state == ComponentLifecycleState.STOPPED
            assert not component._event_dispatcher.is_running
            assert handler.events == []
        else:
            await asyncio.wait_for(component.start(), timeout=1.0)
            if role == "tcp_client":
                await component.wait_until_connected(timeout_seconds=1.0)
            assert component.lifecycle_state == ComponentLifecycleState.RUNNING
        if role in ("udp_receiver", "multicast_receiver"):
            assert component._runtime.stop_waiter is None
            assert component._runtime.stop_owner_task is None
        else:
            assert component._stop_waiter is None
            if role == "tcp_client":
                assert component._stop_owner_task is None


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cancel_first_starter", [False, True])
async def test_start_joins_shutdown_before_creating_runtime_resources(
    role, mode, cancel_first_starter, monkeypatch, unused_tcp_port
):
    handler = _RestartHandler()
    stop_entered = asyncio.Event()
    restart_entered = asyncio.Event()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:
        await component.start()
        if role == "tcp_client":
            await component.wait_until_connected(timeout_seconds=1.0)
        old_worker = component._event_dispatcher._worker_task
        original_stop = component._event_dispatcher.stop

        async def observed_stop():
            stop_entered.set()
            await original_stop()

        async def restart():
            restart_entered.set()
            await component.start()

        monkeypatch.setattr(component._event_dispatcher, "stop", observed_stop)
        owner = asyncio.create_task(component.stop())
        starters = []
        try:
            await asyncio.wait_for(handler.stopping_started.wait(), timeout=1.0)
            if mode == EventDispatchMode.BACKGROUND:
                await asyncio.wait_for(stop_entered.wait(), timeout=1.0)
                assert component.lifecycle_state == ComponentLifecycleState.STOPPED
            else:
                assert component.lifecycle_state == ComponentLifecycleState.STOPPING
            starting = asyncio.create_task(restart())
            starters.append(starting)
            await asyncio.wait_for(restart_entered.wait(), timeout=1.0)
            assert not starting.done()
            assert component._event_dispatcher._worker_task is old_worker
            assert component.dispatcher_runtime_stats.dropped_stop_phase_total == 0

            if cancel_first_starter:
                starting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(starting, timeout=1.0)
                assert not owner.done()
                restart_entered.clear()
                starting = asyncio.create_task(restart())
                starters.append(starting)
                await asyncio.wait_for(restart_entered.wait(), timeout=1.0)

            handler.release_stopping.set()
            await asyncio.wait_for(asyncio.gather(owner, starting), timeout=1.0)
            await asyncio.wait_for(handler.restarted.wait(), timeout=1.0)
            if role == "tcp_client":
                await component.wait_until_connected(timeout_seconds=1.0)
            assert component.lifecycle_state == ComponentLifecycleState.RUNNING
            assert [
                event.current
                for event in handler.events
                if isinstance(event, ComponentLifecycleChangedEvent)
            ] == [
                ComponentLifecycleState.STARTING,
                ComponentLifecycleState.RUNNING,
                ComponentLifecycleState.STOPPING,
                ComponentLifecycleState.STOPPED,
                ComponentLifecycleState.STARTING,
                ComponentLifecycleState.RUNNING,
            ]
            assert component.dispatcher_runtime_stats.dropped_stop_phase_total == 0
        finally:
            handler.release_stopping.set()
            await asyncio.gather(owner, *starters, return_exceptions=True)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("spawn_child", [False, True])
async def test_start_from_shutdown_handler_raises_public_error(
    role, mode, spawn_child, monkeypatch, unused_tcp_port
):
    errors = []
    trigger = (
        ComponentLifecycleState.STOPPING
        if mode == EventDispatchMode.INLINE
        else ComponentLifecycleState.STOPPED
    )

    class Handler(_Handler):
        async def on_event(self, event):
            await super().on_event(event)
            if isinstance(event, ComponentLifecycleChangedEvent) and event.current == trigger:
                try:
                    if spawn_child:
                        await asyncio.create_task(component.start())
                    else:
                        await component.start()
                except Exception as error:
                    errors.append(error)

    handler = Handler()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:
        await component.start()
        if role == "tcp_client":
            await component.wait_until_connected(timeout_seconds=1.0)
        await asyncio.wait_for(component.stop(), timeout=1.0)
        assert len(errors) == 1
        assert isinstance(errors[0], NetworkRuntimeError)
        _assert_terminal_events(component, handler, role)


@pytest.mark.parametrize("cancel_first_starter", [False, True])
async def test_client_restart_joins_natural_supervisor_shutdown(
    cancel_first_starter, monkeypatch, unused_tcp_port
):
    handler = _RestartHandler()
    restart_entered = asyncio.Event()
    async with _component(
        "tcp_client", EventDispatchMode.BACKGROUND, handler, monkeypatch, unused_tcp_port
    ) as client:
        await client.start()
        connection = await client.wait_until_connected(timeout_seconds=1.0)
        supervisor = client._supervisor_task
        worker = client._event_dispatcher._worker_task
        starters = []
        try:
            await connection.close()
            await asyncio.wait_for(handler.stopping_started.wait(), timeout=1.0)
            assert client.lifecycle_state == ComponentLifecycleState.STOPPED
            assert client._stop_waiter is None

            async def restart():
                restart_entered.set()
                await client.start()

            starting = asyncio.create_task(restart())
            starters.append(starting)
            await asyncio.wait_for(restart_entered.wait(), timeout=1.0)
            assert not starting.done()
            assert client._event_dispatcher._worker_task is worker
            assert client.dispatcher_runtime_stats.dropped_stop_phase_total == 0
            if cancel_first_starter:
                starting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(starting, timeout=1.0)
                assert not supervisor.done()
                restart_entered.clear()
                starting = asyncio.create_task(restart())
                starters.append(starting)
                await asyncio.wait_for(restart_entered.wait(), timeout=1.0)

            handler.release_stopping.set()
            await asyncio.wait_for(starting, timeout=1.0)
            await asyncio.wait_for(handler.restarted.wait(), timeout=1.0)
            await client.wait_until_connected(timeout_seconds=1.0)
            assert supervisor.done()
            assert client._supervisor_task is not supervisor
            assert client.lifecycle_state == ComponentLifecycleState.RUNNING
            assert client.dispatcher_runtime_stats.dropped_stop_phase_total == 0
        finally:
            handler.release_stopping.set()
            await asyncio.gather(*starters, return_exceptions=True)


@pytest.mark.parametrize("role", ROLES)
async def test_cancelled_external_inline_stop_waits_for_active_handler(
    role, monkeypatch, unused_tcp_port
):
    entered_handler = asyncio.Event()
    release_handler = asyncio.Event()
    finished_handler = asyncio.Event()
    planned_stop = asyncio.Event()
    waiter_entered = asyncio.Event()
    ordering_errors = []

    class BlockingBytes(_Handler):
        async def on_event(self, event):
            await super().on_event(event)
            if isinstance(event, BytesReceivedEvent):
                entered_handler.set()
                try:
                    await release_handler.wait()
                finally:
                    finished_handler.set()
            elif isinstance(event, ConnectionClosedEvent) or (
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current
                in (ComponentLifecycleState.STOPPING, ComponentLifecycleState.STOPPED)
            ):
                if not finished_handler.is_set():
                    ordering_errors.append(event)

    handler = BlockingBytes()
    async with _component(
        role, EventDispatchMode.INLINE, handler, monkeypatch, unused_tcp_port
    ) as component:
        if role.endswith("receiver"):

            async def hold_receive(*args):
                await asyncio.Future()

            monkeypatch.setattr(component, "_recv_nonblocking", hold_receive)
        await component.start()
        if role == "tcp_client":
            connection = await component.wait_until_connected(timeout_seconds=1.0)
            resource_id = connection.connection_id
        elif role == "tcp_server":
            resource_id = component._component_id
        else:
            resource_id = component._connection_id
        receive_task = component._task if role.endswith("receiver") else None
        emitter = asyncio.create_task(
            component._event_dispatcher.emit_and_wait(
                BytesReceivedEvent(resource_id=resource_id, data=b"hold")
            )
        )
        planner_name = "_plan_stop_snapshot" if role.endswith("receiver") else "_plan_stop"
        planner = getattr(component, planner_name)

        async def observed_plan():
            plan = await planner()
            planned_stop.set()
            return plan

        monkeypatch.setattr(component, planner_name, observed_plan)
        owner = None
        waiter = None
        try:
            await asyncio.wait_for(entered_handler.wait(), timeout=1.0)
            owner = asyncio.create_task(component.stop())
            await asyncio.wait_for(planned_stop.wait(), timeout=1.0)

            async def join_stop():
                waiter_entered.set()
                await component.stop()

            waiter = asyncio.create_task(join_stop())
            await asyncio.wait_for(waiter_entered.wait(), timeout=1.0)
            for _ in range(2):
                owner.cancel()
                checkpoint = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
                await checkpoint
                assert not owner.done()
            assert not waiter.done()
            assert not ordering_errors
            release_handler.set()
            results = await asyncio.wait_for(
                asyncio.gather(owner, waiter, emitter, return_exceptions=True), timeout=1.0
            )
            assert isinstance(results[0], asyncio.CancelledError)
            assert results[1:] == [None, None]
            assert not ordering_errors
            _assert_terminal_events(component, handler, role)
        finally:
            release_handler.set()
            await asyncio.gather(
                emitter,
                *[task for task in (owner, waiter) if task is not None],
                return_exceptions=True,
            )
            if receive_task is not None and not receive_task.done():
                receive_task.cancel()
                await asyncio.gather(receive_task, return_exceptions=True)


@pytest.mark.parametrize("role", ["udp_receiver", "multicast_receiver"])
@pytest.mark.parametrize("mode", MODES)
async def test_receiver_stop_from_held_running_handler_finishes_startup(
    role, mode, monkeypatch, unused_tcp_port
):
    opened_queued = asyncio.Event()
    stop_requested = asyncio.Event()
    release_handler = asyncio.Event()
    handler_finished = asyncio.Event()
    reconciliation_finished = asyncio.Event()
    release_reconciliation = asyncio.Event()
    close_planned = asyncio.Event()
    external_stop_entered = asyncio.Event()
    ordering_errors = []

    class StopWhileRunning(_Handler):
        async def on_event(self, event):
            await super().on_event(event)
            if (
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current == ComponentLifecycleState.RUNNING
            ):
                if mode == EventDispatchMode.BACKGROUND:
                    await opened_queued.wait()
                await component.stop()
                stop_requested.set()
                try:
                    await release_handler.wait()
                finally:
                    handler_finished.set()
            elif isinstance(event, ConnectionClosedEvent) or (
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current
                in (ComponentLifecycleState.STOPPING, ComponentLifecycleState.STOPPED)
            ):
                if not handler_finished.is_set():
                    ordering_errors.append(event)

    handler = StopWhileRunning()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:
        initial_tasks = asyncio.all_tasks()
        enqueue = component._event_dispatcher._enqueue
        reconcile = component._publish_deferred_close_after_opened_event
        publish_close = component._publish_closed_event_if_needed

        async def observed_enqueue(queued_event):
            accepted = await enqueue(queued_event)
            if accepted and isinstance(queued_event.event, ConnectionOpenedEvent):
                opened_queued.set()
            return accepted

        async def held_reconciliation():
            result = await reconcile()
            if not reconciliation_finished.is_set():
                assert result is False
                reconciliation_finished.set()
                await release_reconciliation.wait()
            return result

        async def observed_close(snapshot):
            result = await publish_close(snapshot)
            close_planned.set()
            return result

        async def external_stop():
            external_stop_entered.set()
            await component.stop()

        monkeypatch.setattr(component._event_dispatcher, "_enqueue", observed_enqueue)
        monkeypatch.setattr(component, "_publish_closed_event_if_needed", observed_close)
        if mode == EventDispatchMode.BACKGROUND:
            monkeypatch.setattr(
                component, "_publish_deferred_close_after_opened_event", held_reconciliation
            )
        startup = asyncio.create_task(component.start())
        stop = None
        try:
            await asyncio.wait_for(stop_requested.wait(), timeout=1.0)
            if mode == EventDispatchMode.BACKGROUND:
                await asyncio.wait_for(reconciliation_finished.wait(), timeout=1.0)
                assert opened_queued.is_set()
            stop = asyncio.create_task(external_stop())
            await asyncio.wait_for(external_stop_entered.wait(), timeout=1.0)
            assert not startup.done()
            assert not stop.done()
            assert not ordering_errors

            release_handler.set()
            await asyncio.wait_for(close_planned.wait(), timeout=1.0)
            release_reconciliation.set()
            _, pending = await asyncio.wait({startup, stop}, timeout=1.0)
            assert not pending, "startup and deferred stop still wait on each other"
            if mode == EventDispatchMode.BACKGROUND:
                assert isinstance(startup.exception(), RuntimeError)
                assert "dropped" in str(startup.exception())
            else:
                assert startup.result() is None
            assert stop.result() is None
            assert not ordering_errors
            assert not any(isinstance(event, ConnectionOpenedEvent) for event in handler.events)
            _assert_terminal_events(component, handler, role)
            assert component._runtime.opening_event_task is None
            assert component._runtime.stop_waiter is None
            assert component._runtime.deferred_close_event_waiter is None
            assert not any(not task.done() for task in component._deferred_stop_completion_tasks)
            assert not (asyncio.all_tasks() - initial_tasks)
        finally:
            release_handler.set()
            release_reconciliation.set()
            tasks = {startup, *([stop] if stop is not None else [])}
            _, pending = await asyncio.wait(tasks, timeout=1.0)
            if pending:
                # Break only the old regression's stranded publication future;
                # cancelling startup would make its rollback join the same cycle.
                waiter = component._runtime.deferred_close_event_waiter
                if waiter is not None and not waiter.done():
                    waiter.set_exception(RuntimeError("release stranded close during test cleanup"))
                    waiter.exception()
            await asyncio.gather(*tasks, return_exceptions=True)
