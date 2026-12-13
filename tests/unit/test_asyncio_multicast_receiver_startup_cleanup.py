"""
Unit tests for multicast receiver startup rollback and cleanup.

Multicast setup has several OS-dependent failure points, so this file focuses
on deterministic cleanup when bind, join, receive-loop, or stop paths fail.
The goal is to keep lifecycle events and socket teardown coherent even when
the environment refuses multicast operations.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from aionetx.api.component_lifecycle_state import ComponentLifecycleState
from aionetx.api.component_lifecycle_changed_event import ComponentLifecycleChangedEvent
from aionetx.api.connection_events import ConnectionClosedEvent, ConnectionOpenedEvent
from aionetx.api.connection_lifecycle import ConnectionState
from aionetx.api.event_delivery_settings import (
    EventDeliverySettings,
    EventDispatchMode,
    EventHandlerFailurePolicy,
)
from aionetx.api.handler_failure_policy_stop_event import HandlerFailurePolicyStopEvent
from aionetx.api.multicast_receiver_settings import MulticastReceiverSettings
from aionetx.implementations.asyncio_impl import (
    _asyncio_datagram_receiver_base as datagram_base_module,
)
from aionetx.implementations.asyncio_impl import asyncio_multicast_receiver as multicast_module
from aionetx.implementations.asyncio_impl.asyncio_multicast_receiver import (
    AsyncioMulticastReceiver,
)
from tests.helpers import drain_awaitable_ignoring_cancelled


class NoopHandler:
    async def on_event(self, event) -> None:
        return None


class FailOnOpenedHandler:
    async def on_event(self, event) -> None:
        if isinstance(event, ConnectionOpenedEvent):
            raise RuntimeError("boom-on-opened")


class StopOnStartingHandler:
    def __init__(self) -> None:
        self.events: list[object] = []
        self.receiver: AsyncioMulticastReceiver | None = None

    async def on_event(self, event) -> None:
        self.events.append(event)
        if (
            self.receiver is not None
            and isinstance(event, ComponentLifecycleChangedEvent)
            and event.current == ComponentLifecycleState.STARTING
        ):
            await self.receiver.stop()


class BlockingStoppingHandler:
    def __init__(self) -> None:
        self.events: list[object] = []
        self.stopping_seen = asyncio.Event()
        self.release_stopping = asyncio.Event()

    async def on_event(self, event) -> None:
        self.events.append(event)
        if (
            isinstance(event, ComponentLifecycleChangedEvent)
            and event.current == ComponentLifecycleState.STOPPING
        ):
            self.stopping_seen.set()
            await self.release_stopping.wait()


class RecordAndFailOnStoppingHandler:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def on_event(self, event) -> None:
        self.events.append(event)
        if (
            isinstance(event, ComponentLifecycleChangedEvent)
            and event.current == ComponentLifecycleState.STOPPING
        ):
            raise RuntimeError("multicast-stopping-publication-failed")


@pytest.mark.asyncio
@pytest.mark.multicast
@pytest.mark.reliability_smoke
async def test_multicast_start_failure_cleans_dispatcher_and_state(
    awaitable_recording_event_handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_bind(self: socket.socket, address: tuple[str, int]) -> None:
        raise OSError("bind-failed")

    monkeypatch.setattr(socket.socket, "bind", failing_bind)

    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.1",
            port=20001,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=awaitable_recording_event_handler,
    )

    with pytest.raises(OSError, match="bind-failed"):
        await receiver.start()

    lifecycle_states = [
        event.current
        for event in awaitable_recording_event_handler.lifecycle_events
        if event.resource_id == receiver._connection_id  # type: ignore[attr-defined]
    ]
    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert lifecycle_states == [ComponentLifecycleState.STARTING, ComponentLifecycleState.STOPPED]
    assert awaitable_recording_event_handler.closed_events == []
    await receiver.stop()


@pytest.mark.asyncio
async def test_multicast_join_failure_cleans_up_state(
    awaitable_recording_event_handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_setsockopt = socket.socket.setsockopt

    def failing_setsockopt(self: socket.socket, level: int, optname: int, value) -> None:
        if level == socket.IPPROTO_IP and optname == socket.IP_ADD_MEMBERSHIP:
            raise OSError("join-failed")
        return original_setsockopt(self, level, optname, value)

    monkeypatch.setattr(socket.socket, "setsockopt", failing_setsockopt)

    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.1",
            port=20002,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=awaitable_recording_event_handler,
    )

    with pytest.raises(OSError, match="join-failed"):
        await receiver.start()

    lifecycle_states = [
        event.current
        for event in awaitable_recording_event_handler.lifecycle_events
        if event.resource_id == receiver._connection_id  # type: ignore[attr-defined]
    ]
    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert lifecycle_states == [ComponentLifecycleState.STARTING, ComponentLifecycleState.STOPPED]
    assert awaitable_recording_event_handler.closed_events == []


@pytest.mark.asyncio
async def test_multicast_join_failure_rolls_back_without_closed_event(
    awaitable_recording_event_handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_setsockopt = socket.socket.setsockopt

    def failing_setsockopt(self: socket.socket, level: int, optname: int, value) -> None:
        if level == socket.IPPROTO_IP and optname == socket.IP_ADD_MEMBERSHIP:
            raise OSError("join-failed")
        return original_setsockopt(self, level, optname, value)

    monkeypatch.setattr(socket.socket, "setsockopt", failing_setsockopt)

    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.10",
            port=20102,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=awaitable_recording_event_handler,
    )

    with pytest.raises(OSError, match="join-failed"):
        await receiver.start()

    lifecycle_states = [
        event.current
        for event in awaitable_recording_event_handler.lifecycle_events
        if event.resource_id == receiver._connection_id  # type: ignore[attr-defined]
    ]
    assert lifecycle_states == [ComponentLifecycleState.STARTING, ComponentLifecycleState.STOPPED]
    assert awaitable_recording_event_handler.closed_events == []


@pytest.mark.asyncio
@pytest.mark.multicast
async def test_multicast_opened_handler_failure_rolls_back_runtime_resources() -> None:
    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.11",
            port=20111,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
            event_delivery=EventDeliverySettings(
                dispatch_mode=EventDispatchMode.INLINE,
                handler_failure_policy=EventHandlerFailurePolicy.RAISE_IN_INLINE_MODE,
            ),
        ),
        event_handler=FailOnOpenedHandler(),
    )

    with pytest.raises(RuntimeError, match="boom-on-opened"):
        await receiver.start()

    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert receiver._socket is None  # type: ignore[attr-defined]
    assert receiver._task is None  # type: ignore[attr-defined]
    assert not receiver._event_dispatcher.is_running  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dispatch_mode",
    [EventDispatchMode.INLINE, EventDispatchMode.BACKGROUND],
)
async def test_multicast_starting_handler_stop_aborts_startup_without_resources(
    dispatch_mode: EventDispatchMode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SocketSetupShouldNotRun:
        AF_INET = socket.AF_INET
        SOCK_DGRAM = socket.SOCK_DGRAM
        IPPROTO_UDP = socket.IPPROTO_UDP

        @staticmethod
        def socket(*args, **kwargs):
            del args, kwargs
            raise AssertionError("socket setup should not continue after STARTING stop")

    monkeypatch.setattr(multicast_module, "socket", SocketSetupShouldNotRun)

    handler = StopOnStartingHandler()
    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.12",
            port=20112,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
            event_delivery=EventDeliverySettings(dispatch_mode=dispatch_mode),
        ),
        event_handler=handler,
    )
    handler.receiver = receiver

    await receiver.start()
    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED

    lifecycle_states = [
        event.current
        for event in handler.events
        if isinstance(event, ComponentLifecycleChangedEvent)
    ]
    assert lifecycle_states == [
        ComponentLifecycleState.STARTING,
        ComponentLifecycleState.STOPPING,
        ComponentLifecycleState.STOPPED,
    ]
    assert not any(isinstance(event, ConnectionOpenedEvent) for event in handler.events)
    assert not any(isinstance(event, ConnectionClosedEvent) for event in handler.events)
    assert not receiver._running  # type: ignore[attr-defined]
    assert receiver._socket is None  # type: ignore[attr-defined]
    assert receiver._task is None  # type: ignore[attr-defined]
    assert receiver._event_dispatcher.is_running is False  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_multicast_drop_membership_failure_is_suppressed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original_setsockopt = socket.socket.setsockopt

    def failing_drop_membership(self: socket.socket, level: int, optname: int, value) -> None:
        if level == socket.IPPROTO_IP and optname == socket.IP_DROP_MEMBERSHIP:
            raise OSError("drop-failed")
        return original_setsockopt(self, level, optname, value)

    monkeypatch.setattr(socket.socket, "setsockopt", failing_drop_membership)
    caplog.set_level("WARNING")

    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.1",
            port=20003,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=NoopHandler(),
    )

    await receiver.start()
    await receiver.stop()
    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert any("IP_DROP_MEMBERSHIP failure" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_multicast_start_failure_logs_socket_close_cleanup_error(
    awaitable_recording_event_handler,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original_socket_cls = socket.socket

    class _FailingCloseSocket(original_socket_cls):  # type: ignore[misc]
        def bind(self, address: tuple[str, int]) -> None:
            raise OSError("bind-failed")

        def close(self) -> None:
            raise OSError("close-failed")

    monkeypatch.setattr(multicast_module.socket, "socket", _FailingCloseSocket)
    caplog.set_level("WARNING")

    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.20",
            port=20120,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=awaitable_recording_event_handler,
    )

    with pytest.raises(OSError, match="bind-failed"):
        await receiver.start()

    assert any(
        "startup cleanup could not close socket cleanly" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_multicast_receive_loop_runtime_failure_emits_error_and_stops(
    awaitable_recording_event_handler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailingLoop:
        async def sock_recvfrom(self, _sock: socket.socket, _size: int):
            raise RuntimeError("recv-failed")

    monkeypatch.setattr(datagram_base_module.asyncio, "get_running_loop", lambda: _FailingLoop())

    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.2",
            port=20004,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=awaitable_recording_event_handler,
    )
    await receiver.start()
    receive_task = receiver._task
    assert receive_task is not None
    await asyncio.wait_for(awaitable_recording_event_handler.error_observed.wait(), timeout=1.0)
    await asyncio.wait_for(awaitable_recording_event_handler.connection_closed.wait(), timeout=1.0)
    await asyncio.wait_for(receive_task, timeout=1.0)

    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert receiver._socket is None  # type: ignore[attr-defined]
    assert len(awaitable_recording_event_handler.closed_events) == 1


@pytest.mark.asyncio
async def test_multicast_receiver_stop_from_starting_state_does_not_emit_closed_event(
    awaitable_recording_event_handler,
) -> None:
    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.3",
            port=20005,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=awaitable_recording_event_handler,
    )
    receiver._runtime.lifecycle_state = ComponentLifecycleState.STARTING  # type: ignore[attr-defined]
    receiver._runtime.connection_state = ConnectionState.CREATED  # type: ignore[attr-defined]

    await receiver.stop()

    assert awaitable_recording_event_handler.closed_events == []


@pytest.mark.asyncio
@pytest.mark.multicast
async def test_multicast_receiver_stop_component_failure_during_stopping_publishes_single_terminal_sequence() -> (
    None
):
    handler = RecordAndFailOnStoppingHandler()
    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.5",
            port=20007,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
            event_delivery=EventDeliverySettings(
                dispatch_mode=EventDispatchMode.BACKGROUND,
                handler_failure_policy=EventHandlerFailurePolicy.STOP_COMPONENT,
            ),
        ),
        event_handler=handler,
    )

    await receiver.start()
    await asyncio.wait_for(receiver.stop(), timeout=1.0)

    stop_relevant_events = [
        event
        for event in handler.events
        if isinstance(event, (ConnectionClosedEvent, HandlerFailurePolicyStopEvent))
        or (
            isinstance(event, ComponentLifecycleChangedEvent)
            and event.current in (ComponentLifecycleState.STOPPING, ComponentLifecycleState.STOPPED)
        )
    ]

    assert [
        (
            event.current
            if isinstance(event, ComponentLifecycleChangedEvent)
            else type(event).__name__
        )
        for event in stop_relevant_events
    ] == [
        ComponentLifecycleState.STOPPING,
        "HandlerFailurePolicyStopEvent",
        "ConnectionClosedEvent",
        ComponentLifecycleState.STOPPED,
    ]
    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert receiver._socket is None  # type: ignore[attr-defined]
    assert receiver._task is None  # type: ignore[attr-defined]
    assert receiver._event_dispatcher.is_running is False  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_multicast_receiver_overlapping_stop_calls_publish_one_stop_sequence() -> None:
    handler = BlockingStoppingHandler()
    receiver = AsyncioMulticastReceiver(
        settings=MulticastReceiverSettings(
            group_ip="239.255.0.4",
            port=20006,
            bind_ip="0.0.0.0",
            interface_ip="127.0.0.1",
        ),
        event_handler=handler,
    )
    first_stop_task: asyncio.Task[None] | None = None
    second_stop_task: asyncio.Task[None] | None = None
    try:
        await receiver.start()
        original_task = receiver._task  # type: ignore[attr-defined]

        first_stop_task = asyncio.create_task(receiver.stop())
        await asyncio.wait_for(handler.stopping_seen.wait(), timeout=1.0)

        second_stop_task = asyncio.create_task(receiver.stop())
        await asyncio.sleep(0)
        assert not second_stop_task.done()

        handler.release_stopping.set()
        await asyncio.wait_for(
            asyncio.gather(first_stop_task, second_stop_task),
            timeout=1.0,
        )

        stop_lifecycle_events = [
            event
            for event in handler.events
            if (
                isinstance(event, ComponentLifecycleChangedEvent)
                and event.current
                in (ComponentLifecycleState.STOPPING, ComponentLifecycleState.STOPPED)
            )
        ]
        closed_events = [
            event for event in handler.events if isinstance(event, ConnectionClosedEvent)
        ]
        assert [event.current for event in stop_lifecycle_events] == [
            ComponentLifecycleState.STOPPING,
            ComponentLifecycleState.STOPPED,
        ]
        assert len(closed_events) == 1
        assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
        assert receiver._socket is None  # type: ignore[attr-defined]
        assert receiver._task is None  # type: ignore[attr-defined]
        assert original_task is not None and original_task.done()
        assert receiver._event_dispatcher.is_running is False  # type: ignore[attr-defined]
    finally:
        handler.release_stopping.set()
        for task in (first_stop_task, second_stop_task):
            if task is not None and not task.done():
                task.cancel()
                await drain_awaitable_ignoring_cancelled(task)
        await receiver.stop()
