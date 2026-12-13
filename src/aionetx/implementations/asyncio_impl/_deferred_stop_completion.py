"""Shared task ownership and waiter settlement for deferred transport stops."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, cast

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
    retain_task: Callable[[asyncio.Task[None]], None],
) -> None:
    """Retain deferred cleanup until its waiter and owner registry have settled."""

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

    retain_task(asyncio.create_task(_complete(), name="aionetx-deferred-stop-completion"))


async def wait_for_deferred_closes(waiters: tuple[asyncio.Future[None], ...]) -> None:
    """Wait for close publication without passing cancellation into shared waiters."""
    await asyncio.gather(*(asyncio.shield(waiter) for waiter in waiters))


async def publish_stop_event(
    dispatcher: AsyncioEventDispatcher, publication: Coroutine[Any, Any, None]
) -> None:
    """Preserve queued stop publication while retaining inline cancellation."""
    if dispatcher.current_task_would_deliver_inline():
        await publication
        return
    task = asyncio.create_task(publication)
    await await_task_completion_preserving_cancellation(cast(asyncio.Task[object], task))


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
