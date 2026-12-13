from __future__ import annotations

import asyncio
import contextlib
import gc
import logging

import pytest

from aionetx.api.bytes_received_event import BytesReceivedEvent
from aionetx.api.event_delivery_settings import EventDeliverySettings, EventHandlerFailurePolicy
from aionetx.implementations.asyncio_impl.event_dispatcher import AsyncioEventDispatcher

pytestmark = pytest.mark.behavior_critical


class _Handler:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.events = []

    async def on_event(self, event):
        if isinstance(event, BytesReceivedEvent) and event.resource_id == "fail":
            self.started.set()
            await self.release.wait()
            raise ValueError("handler failed")
        self.events.append(event)


def _event(resource):
    return BytesReceivedEvent(resource_id=resource, data=b"")


def _dispatcher(handler, callback):
    return AsyncioEventDispatcher(
        handler,
        EventDeliverySettings(
            max_pending_events=1,
            handler_failure_policy=EventHandlerFailurePolicy.STOP_COMPONENT,
        ),
        logging.getLogger("worker-failure-test"),
        stop_component_callback=callback,
    )


async def _worker_finished(worker):
    finished = asyncio.get_running_loop().create_future()
    worker.add_done_callback(lambda task: finished.set_result(None))
    await asyncio.wait_for(finished, timeout=1.0)


@pytest.mark.parametrize("stop_first", [False, True])
async def test_worker_failure_is_retrieved_logged_and_rejects_later_events(caplog, stop_first):
    handler = _Handler()
    error = RuntimeError("stop callback failed")
    diagnostics = []
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()

    def record_diagnostic(loop, context):
        diagnostics.append(context)

    async def fail_stop():
        if stop_first:
            await dispatcher.stop()
        raise error

    dispatcher = _dispatcher(handler, fail_stop)
    assert not dispatcher.runtime_stats.worker_failed
    loop.set_exception_handler(record_diagnostic)
    worker = None
    try:
        await dispatcher.start()
        worker = dispatcher._worker_task
        await dispatcher.emit(_event("fail"))
        await asyncio.wait_for(handler.started.wait(), timeout=1.0)
        handler.release.set()
        await _worker_finished(worker)

        assert dispatcher.runtime_stats.worker_failed
        assert not dispatcher.is_running
        assert dispatcher.is_stopping is stop_first
        assert not worker._log_traceback
        assert any(
            record.getMessage() == "Background event dispatcher worker failed."
            and record.exc_info[1] is error
            for record in caplog.records
        )
        observed = list(handler.events)
        for emit in (dispatcher.emit, dispatcher.emit_and_wait):
            with pytest.raises(RuntimeError, match="worker failed") as raised:
                await emit(_event("later"))
            assert raised.value.__cause__ is error
        assert handler.events == observed
        await dispatcher.stop()
        assert dispatcher.runtime_stats.worker_failed
        gc.collect()
        assert not any(
            "exception was never retrieved" in item.get("message", "") for item in diagnostics
        )
    finally:
        handler.release.set()
        await dispatcher.stop()
        if worker is not None and worker.done() and not worker.cancelled():
            worker.exception()
        loop.set_exception_handler(previous_handler)


@pytest.mark.parametrize("blocked_barrier", [False, True])
async def test_worker_failure_releases_queued_barrier_and_blocked_producer(
    blocked_barrier, monkeypatch
):
    handler = _Handler()
    error = RuntimeError("stop callback failed")
    queued = asyncio.Event()
    blocked = asyncio.Event()

    async def fail_stop():
        raise error

    dispatcher = _dispatcher(handler, fail_stop)
    enqueue = dispatcher._enqueue

    async def observe_enqueue(item):
        if item.event.resource_id == "blocked":
            blocked.set()
        accepted = await enqueue(item)
        if item.event.resource_id == "queued":
            queued.set()
        return accepted

    monkeypatch.setattr(dispatcher, "_enqueue", observe_enqueue)
    await dispatcher.start()
    worker = dispatcher._worker_task
    tasks = []
    try:
        await dispatcher.emit(_event("fail"))
        await asyncio.wait_for(handler.started.wait(), timeout=1.0)
        barrier = asyncio.create_task(dispatcher.emit_and_wait(_event("queued")))
        tasks.append(barrier)
        await asyncio.wait_for(queued.wait(), timeout=1.0)
        emit = dispatcher.emit_and_wait if blocked_barrier else dispatcher.emit
        producer = asyncio.create_task(emit(_event("blocked")))
        tasks.append(producer)
        await asyncio.wait_for(blocked.wait(), timeout=1.0)
        assert not producer.done()
        handler.release.set()

        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=1.0
        )
        assert results[0] is error
        assert isinstance(results[1], RuntimeError)
        assert results[1].__cause__ is error
        assert dispatcher.runtime_stats.worker_failed
        assert dispatcher.runtime_stats.queue_depth == 0
        assert not any(
            isinstance(event, BytesReceivedEvent) and event.resource_id in ("queued", "blocked")
            for event in handler.events
        )
    finally:
        handler.release.set()
        await dispatcher.stop()
        await asyncio.gather(*tasks, return_exceptions=True)
        if worker.done() and not worker.cancelled():
            worker.exception()


async def test_failed_worker_preserves_explicit_inline_cleanup_and_explicit_restart():
    handler = _Handler()
    error = RuntimeError("stop callback failed")

    async def fail_stop():
        raise error

    dispatcher = _dispatcher(handler, fail_stop)
    await dispatcher.start()
    worker = dispatcher._worker_task
    try:
        await dispatcher.emit(_event("fail"))
        await asyncio.wait_for(handler.started.wait(), timeout=1.0)
        handler.release.set()
        await _worker_finished(worker)
        before = dispatcher.runtime_stats

        with dispatcher.inline_delivery_context():
            await dispatcher.emit_and_wait(_event("cleanup"))
        assert dispatcher.runtime_stats.worker_failed
        await dispatcher.start()
        assert not dispatcher.runtime_stats.worker_failed
        assert dispatcher.runtime_stats.enqueued_total == before.enqueued_total
        await dispatcher.emit_and_wait(_event("restarted"))
        assert [event.resource_id for event in handler.events][-2:] == ["cleanup", "restarted"]
        assert dispatcher.runtime_stats.enqueued_total == before.enqueued_total + 1
    finally:
        handler.release.set()
        await dispatcher.stop()
        if worker.done() and not worker.cancelled():
            worker.exception()


async def test_stop_awaiter_observes_original_worker_failure():
    handler = _Handler()
    error = RuntimeError("stop callback failed")
    stopping = asyncio.Event()

    async def fail_stop():
        raise error

    dispatcher = _dispatcher(handler, fail_stop)
    await dispatcher.start()
    worker = dispatcher._worker_task
    stop_task = None
    try:
        await dispatcher.emit(_event("fail"))
        await asyncio.wait_for(handler.started.wait(), timeout=1.0)

        async def stop():
            stopping.set()
            await dispatcher.stop()

        stop_task = asyncio.create_task(stop())
        await asyncio.wait_for(stopping.wait(), timeout=1.0)
        handler.release.set()
        with pytest.raises(RuntimeError) as raised:
            await asyncio.wait_for(stop_task, timeout=1.0)
        assert raised.value is error
        assert dispatcher.runtime_stats.worker_failed
    finally:
        handler.release.set()
        with contextlib.suppress(RuntimeError):
            await dispatcher.stop()
        if stop_task is not None:
            await asyncio.gather(stop_task, return_exceptions=True)
        if worker.done() and not worker.cancelled():
            worker.exception()


async def test_cancelled_barrier_after_queue_insertion_does_not_leave_future_exception():
    handler = _Handler()

    async def fail_stop():
        raise RuntimeError("stop callback failed")

    dispatcher = _dispatcher(handler, fail_stop)
    await dispatcher.start()
    worker = dispatcher._worker_task
    barrier = None
    try:
        await dispatcher.emit(_event("fail"))
        await asyncio.wait_for(handler.started.wait(), timeout=1.0)
        async with dispatcher._queue_not_empty:
            barrier = asyncio.create_task(dispatcher.emit_and_wait(_event("abandoned")))
            checkpoint = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(checkpoint.set_result, None)
            await checkpoint
            assert dispatcher.runtime_stats.queue_depth == 1
            barrier.cancel()
            with pytest.raises(asyncio.CancelledError):
                await barrier
        handler.release.set()
        await _worker_finished(worker)
        assert dispatcher.runtime_stats.worker_failed
        gc.collect()
    finally:
        handler.release.set()
        await dispatcher.stop()
        if barrier is not None:
            await asyncio.gather(barrier, return_exceptions=True)
        if worker.done() and not worker.cancelled():
            worker.exception()
