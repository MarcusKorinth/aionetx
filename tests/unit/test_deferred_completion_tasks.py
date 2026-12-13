"""Lifecycle completion includes retained deferred publication tasks."""

from __future__ import annotations

import asyncio
import logging

import pytest

from aionetx.api.bytes_received_event import BytesReceivedEvent
from aionetx.api.component_lifecycle_changed_event import ComponentLifecycleChangedEvent
from aionetx.api.component_lifecycle_state import ComponentLifecycleState
from aionetx.api.connection_events import ConnectionClosedEvent
from aionetx.api.connection_lifecycle import ConnectionRole
from aionetx.api.event_delivery_settings import EventDeliverySettings
from aionetx.implementations.asyncio_impl.asyncio_tcp_connection import AsyncioTcpConnection
from aionetx.implementations.asyncio_impl.event_dispatcher import AsyncioEventDispatcher
from tests.unit.test_asyncio_tcp_connection import _FakeWriter
from tests.unit.test_stop_cancellation_contract import MODES, ROLES, _Handler, _component

pytestmark = pytest.mark.behavior_critical


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("completion_error", [False, True])
async def test_external_stop_joins_retained_handler_stop_tasks(
    role, mode, completion_error, monkeypatch, unused_tcp_port
):
    requested = asyncio.Event()
    release_handler = asyncio.Event()
    tail_entered = asyncio.Event()
    release_tail = asyncio.Event()
    failure = RuntimeError("terminal publication failed")

    class StopFromBytes(_Handler):
        async def on_event(self, event):
            await super().on_event(event)
            if isinstance(event, BytesReceivedEvent):
                await component.stop()
                requested.set()
                await release_handler.wait()

    handler = StopFromBytes()
    async with _component(role, mode, handler, monkeypatch, unused_tcp_port) as component:
        await component.start()
        if role == "tcp_client":
            await component.wait_until_connected(timeout_seconds=1.0)
        if completion_error:
            original_emit = component._emit_lifecycle_event
            create_task = asyncio.create_task

            async def fail_terminal(event):
                await original_emit(event)
                if (
                    isinstance(event, ComponentLifecycleChangedEvent)
                    and event.current == ComponentLifecycleState.STOPPED
                ):
                    raise failure

            def create_with_completion_tail(coro, **kwargs):
                if kwargs.get("name") == "aionetx-deferred-stop-completion":

                    async def hold_tail():
                        await coro
                        tail_entered.set()
                        await release_tail.wait()

                    return create_task(hold_tail(), **kwargs)
                return create_task(coro, **kwargs)

            monkeypatch.setattr(component, "_emit_lifecycle_event", fail_terminal)
            monkeypatch.setattr(asyncio, "create_task", create_with_completion_tail)
        resource_id = (
            component._component_id if role.startswith("tcp") else component._connection_id
        )
        starter = asyncio.create_task(
            component._event_dispatcher.emit_and_wait(
                BytesReceivedEvent(resource_id=resource_id, data=b"stop")
            )
        )
        stopper = None
        try:
            await asyncio.wait_for(requested.wait(), timeout=1.0)
            retained = set(component._deferred_stop_completion_tasks)
            assert retained
            assert all(not task.done() for task in retained)
            entered = asyncio.Event()

            async def stop_externally():
                entered.set()
                await component.stop()

            stopper = asyncio.create_task(stop_externally())
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            assert not stopper.done()
            release_handler.set()
            if completion_error:
                await asyncio.wait_for(tail_entered.wait(), timeout=1.0)
                assert not stopper.done()
                release_tail.set()
            results = await asyncio.wait_for(
                asyncio.gather(starter, stopper, return_exceptions=True), timeout=1.0
            )
            assert results[0] is None
            if completion_error:
                assert results[1] is failure
            else:
                assert results[1] is None
            assert all(task.done() for task in retained)
            assert component.lifecycle_state == ComponentLifecycleState.STOPPED
            assert not component._event_dispatcher.is_running
            assert not [
                task for task in component._deferred_stop_completion_tasks if not task.done()
            ]
        finally:
            release_handler.set()
            release_tail.set()
            await asyncio.gather(starter, *([stopper] if stopper else []), return_exceptions=True)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("next_action", ["stop", "start"])
@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_lifecycle_call_joins_task_after_shared_waiter_is_cleared(
    role, next_action, cancel_caller, monkeypatch, unused_tcp_port
):
    requested = asyncio.Event()
    release_handler = asyncio.Event()
    tail_entered = asyncio.Event()
    release_tail = asyncio.Event()
    create_task = asyncio.create_task

    def create_with_completion_tail(coro, **kwargs):
        if kwargs.get("name") == "aionetx-deferred-stop-completion":

            async def hold_tail():
                await coro
                tail_entered.set()
                await release_tail.wait()

            return create_task(hold_tail(), **kwargs)
        return create_task(coro, **kwargs)

    class StopFromBytes(_Handler):
        async def on_event(self, event):
            await super().on_event(event)
            if isinstance(event, BytesReceivedEvent):
                await component.stop()
                requested.set()
                await release_handler.wait()

    handler = StopFromBytes()
    async with _component(role, MODES[0], handler, monkeypatch, unused_tcp_port) as component:
        await component.start()
        if role == "tcp_client":
            await component.wait_until_connected(timeout_seconds=1.0)
        monkeypatch.setattr(asyncio, "create_task", create_with_completion_tail)
        resource_id = (
            component._component_id if role.startswith("tcp") else component._connection_id
        )
        emitter = asyncio.create_task(
            component._event_dispatcher.emit_and_wait(
                BytesReceivedEvent(resource_id=resource_id, data=b"stop")
            )
        )
        stopper = None
        try:
            await asyncio.wait_for(requested.wait(), timeout=1.0)
            release_handler.set()
            await asyncio.wait_for(tail_entered.wait(), timeout=1.0)
            assert component.lifecycle_state == ComponentLifecycleState.STOPPED
            entered = asyncio.Event()

            async def stop_externally():
                entered.set()
                await getattr(component, next_action)()

            stopper = asyncio.create_task(stop_externally())
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            assert not stopper.done()
            if cancel_caller:
                stopper.cancel()
                checkpoint = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
                await checkpoint
                if next_action == "start":
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(stopper, timeout=1.0)
                    assert any(
                        not task.done() for task in component._deferred_stop_completion_tasks
                    )
                else:
                    assert not stopper.done()
            release_tail.set()
            results = await asyncio.wait_for(
                asyncio.gather(emitter, stopper, return_exceptions=True), timeout=1.0
            )
            assert results[0] is None
            if cancel_caller:
                assert isinstance(results[1], asyncio.CancelledError)
            else:
                assert results[1] is None
            if cancel_caller and next_action == "start":
                await asyncio.wait_for(component.stop(), timeout=1.0)
            assert all(task.done() for task in component._deferred_stop_completion_tasks)
            expected = (
                ComponentLifecycleState.RUNNING
                if next_action == "start" and not cancel_caller
                else ComponentLifecycleState.STOPPED
            )
            assert component.lifecycle_state == expected
        finally:
            release_handler.set()
            release_tail.set()
            await asyncio.gather(emitter, *([stopper] if stopper else []), return_exceptions=True)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_external_close_joins_publisher_after_publication_waiter_settles(
    mode, cancel_caller, monkeypatch
):
    requested = asyncio.Event()
    release_handler = asyncio.Event()
    published = asyncio.Event()
    release_publisher = asyncio.Event()
    closed_events = []

    class Handler:
        async def on_event(self, event):
            if isinstance(event, BytesReceivedEvent):
                await connection.close()
                requested.set()
                await release_handler.wait()
            elif isinstance(event, ConnectionClosedEvent):
                closed_events.append(event)

    dispatcher = AsyncioEventDispatcher(
        event_handler=Handler(),
        delivery=EventDeliverySettings(dispatch_mode=mode),
        logger=logging.getLogger(__name__),
    )
    connection = AsyncioTcpConnection(
        "tcp/client/deferred-task/connection/1",
        ConnectionRole.CLIENT,
        asyncio.StreamReader(),
        _FakeWriter(),
        dispatcher,
        1024,
    )
    original = connection._publish_deferred_close_after_opened_event

    async def hold_publisher_tail():
        result = await original()
        if result:
            published.set()
            await release_publisher.wait()
        return result

    await dispatcher.start()
    await connection.start()
    monkeypatch.setattr(
        connection, "_publish_deferred_close_after_opened_event", hold_publisher_tail
    )
    emitter = asyncio.create_task(
        dispatcher.emit_and_wait(
            BytesReceivedEvent(resource_id=connection.connection_id, data=b"stop")
        )
    )
    stopper = None
    try:
        await asyncio.wait_for(requested.wait(), timeout=1.0)
        publisher = connection._deferred_close_publish_task
        assert publisher is not None
        release_handler.set()
        await asyncio.wait_for(published.wait(), timeout=1.0)
        assert closed_events
        assert connection._pending_deferred_close_waiter() is None
        entered = asyncio.Event()

        async def close_externally():
            entered.set()
            await connection.close()

        stopper = asyncio.create_task(close_externally())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert not stopper.done()
        assert not publisher.done()
        if cancel_caller:
            stopper.cancel()
            checkpoint = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
            await checkpoint
            assert not stopper.done()
            assert not publisher.cancelled()
        release_publisher.set()
        results = await asyncio.wait_for(
            asyncio.gather(emitter, stopper, return_exceptions=True), timeout=1.0
        )
        assert results[0] is None
        if cancel_caller:
            assert isinstance(results[1], asyncio.CancelledError)
        else:
            assert results[1] is None
        assert publisher.done()
        assert len(closed_events) == 1
    finally:
        release_handler.set()
        release_publisher.set()
        await asyncio.gather(emitter, *([stopper] if stopper else []), return_exceptions=True)
        await connection.close()
        await dispatcher.stop()
