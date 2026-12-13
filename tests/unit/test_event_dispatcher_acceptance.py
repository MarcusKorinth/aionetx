from __future__ import annotations

import asyncio
import logging

import pytest

from aionetx.api.bytes_received_event import BytesReceivedEvent
from aionetx.api.event_delivery_settings import EventBackpressurePolicy, EventDeliverySettings
from aionetx.implementations.asyncio_impl.event_dispatcher import AsyncioEventDispatcher

pytestmark = pytest.mark.behavior_critical


class _Handler:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.delivered = []

    async def on_event(self, event):
        if event.resource_id == "first":
            self.started.set()
            await self.release.wait()
        self.delivered.append(event.resource_id)


def _event(resource):
    return BytesReceivedEvent(resource_id=resource, data=b"")


@pytest.mark.parametrize(
    "policy", [EventBackpressurePolicy.DROP_OLDEST, EventBackpressurePolicy.DROP_NEWEST]
)
async def test_required_acceptance_returns_on_enqueue_and_survives_overload(policy):
    handler = _Handler()
    dispatcher = AsyncioEventDispatcher(
        handler,
        EventDeliverySettings(max_pending_events=1, backpressure_policy=policy),
        logging.getLogger(__name__),
    )
    await dispatcher.start()
    try:
        await dispatcher.emit(_event("first"))
        await asyncio.wait_for(handler.started.wait(), timeout=1)
        await asyncio.wait_for(dispatcher.emit(_event("required"), require_acceptance=True), 1)
        assert handler.delivered == []
        await dispatcher.emit(_event("overload"))
        handler.release.set()
        await dispatcher.stop()
        assert handler.delivered == ["first", "required"]
        with pytest.raises(RuntimeError, match="dispatcher stopped"):
            await dispatcher.emit(_event("late"), require_acceptance=True)
    finally:
        handler.release.set()
        await dispatcher.stop()


async def test_required_acceptance_blocked_on_full_queue_reports_shutdown(monkeypatch):
    handler = _Handler()
    dispatcher = AsyncioEventDispatcher(
        handler,
        EventDeliverySettings(max_pending_events=1),
        logging.getLogger(__name__),
    )
    blocked = asyncio.Event()
    stopping = asyncio.Event()
    original_enqueue = dispatcher._enqueue

    async def enqueue(item):
        if item.event.resource_id == "blocked":
            blocked.set()
        return await original_enqueue(item)

    async def stop():
        stopping.set()
        await dispatcher.stop()

    monkeypatch.setattr(dispatcher, "_enqueue", enqueue)
    await dispatcher.start()
    producer = None
    stop_task = None
    try:
        await dispatcher.emit(_event("first"))
        await asyncio.wait_for(handler.started.wait(), timeout=1)
        await dispatcher.emit(_event("queued"))
        producer = asyncio.create_task(dispatcher.emit(_event("blocked"), require_acceptance=True))
        await asyncio.wait_for(blocked.wait(), timeout=1)
        assert not producer.done()
        stop_task = asyncio.create_task(stop())
        await asyncio.wait_for(stopping.wait(), timeout=1)
        with pytest.raises(RuntimeError, match="dispatcher stopped"):
            await asyncio.wait_for(producer, timeout=1)
        handler.release.set()
        await asyncio.wait_for(stop_task, timeout=1)
        assert handler.delivered == ["first", "queued"]
    finally:
        handler.release.set()
        await dispatcher.stop()
        await asyncio.gather(
            *(task for task in (producer, stop_task) if task is not None), return_exceptions=True
        )
