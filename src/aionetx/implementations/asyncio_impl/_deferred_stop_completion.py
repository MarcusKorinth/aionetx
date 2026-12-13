"""Shared completion sequencing and waiter settlement for deferred transport stops."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

from aionetx.api.component_lifecycle_changed_event import ComponentLifecycleChangedEvent
from aionetx.implementations.asyncio_impl.event_dispatcher import AsyncioEventDispatcher
from aionetx.implementations.asyncio_impl.runtime_utils import (
    await_task_completion_preserving_cancellation,
)


def schedule_deferred_stop_completion(
    *,
    stop_waiter: asyncio.Future[None] | None,
    complete: Callable[[], Awaitable[None]],
    clear_waiter: Callable[[asyncio.Future[None] | None], Awaitable[None]],
) -> None:
    """Settle the shared stop waiter after deferred publication and clear its owner."""

    async def _complete() -> None:
        try:
            await complete()
        except (Exception, asyncio.CancelledError) as error:
            if stop_waiter is not None and not stop_waiter.done():
                stop_waiter.set_exception(error)
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    stop_waiter.exception()
        else:
            if stop_waiter is not None and not stop_waiter.done():
                stop_waiter.set_result(None)
        finally:
            await clear_waiter(stop_waiter)

    _ = asyncio.create_task(_complete())


async def wait_for_deferred_closes(waiters: tuple[asyncio.Future[None], ...]) -> None:
    """Wait for close publication without passing cancellation into shared waiters."""
    await asyncio.gather(*(asyncio.shield(waiter) for waiter in waiters))


async def complete_deferred_tcp_stop(
    *,
    dispatcher: AsyncioEventDispatcher,
    publish_lifecycle_event: Callable[[ComponentLifecycleChangedEvent | None], Awaitable[None]],
    stopping_event: ComponentLifecycleChangedEvent | None,
    stopped_event: ComponentLifecycleChangedEvent | None,
    deferred_close_waiters: tuple[asyncio.Future[None], ...],
    supervisor_task: asyncio.Task[object] | None = None,
    stop_dispatcher: bool = True,
) -> None:
    """Publish the TCP terminal sequence, aborting remaining phases on failure."""
    await dispatcher.wait_for_handler_context()
    with dispatcher.inline_delivery_context():
        await publish_lifecycle_event(stopping_event)
        if deferred_close_waiters:
            await wait_for_deferred_closes(deferred_close_waiters)
        if supervisor_task is not None:
            await await_task_completion_preserving_cancellation(supervisor_task)
        await publish_lifecycle_event(stopped_event)
    if stop_dispatcher:
        await dispatcher.stop()
