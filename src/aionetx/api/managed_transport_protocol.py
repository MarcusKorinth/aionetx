"""
Shared lifecycle protocol for managed transport components.

This protocol captures the common start/stop/context-manager behavior that TCP
clients, TCP servers, and datagram receivers all expose.
"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, TypeVar

from aionetx.api.component_lifecycle_state import ComponentLifecycleState

_TManagedTransport = TypeVar("_TManagedTransport", bound="ManagedTransportProtocol")


class ManagedTransportProtocol(Protocol):
    """
    Capability protocol for components with explicit lifecycle management.

    All managed transports use the same transition model:
    ``STOPPED -> STARTING -> RUNNING -> STOPPING -> STOPPED``.
    Failed startup may transition ``STARTING -> STOPPED``.

    Guarantees only shared lifecycle participation via:
    - ``start()``
    - ``stop()``
    - ``lifecycle_state``
    - async context manager (``async with``)

    It intentionally does *not* guarantee connection shape, reconnect behavior,
    background-task strategy, or client/server-specific features.
    """

    @property
    def lifecycle_state(self) -> ComponentLifecycleState:
        """Return current component lifecycle state."""
        raise NotImplementedError

    async def start(self) -> None:
        """
        Start the component lifecycle.

        When no shutdown is active, calling ``start()`` on an already starting
        or running component is a no-op. Startup publishes lifecycle changes;
        a concurrent or handler-origin stop can win and leave it stopped even
        when this call returns normally. TCP client startup begins supervision
        without waiting for a peer connection.

        An external caller arriving during shutdown waits for the shared stop
        outcome before attempting startup. Cancellation of this caller does not
        cancel the shared shutdown. A call from the active shutdown handler or
        its awaited child cannot join that same shutdown and is rejected.

        With BACKGROUND delivery, cancellation during a STARTING handler is
        deferred until that handler returns. INLINE delivery passes caller
        cancellation directly to the handler. See docs/lifecycle.md.

        Raises:
            RuntimeError: If called from a different event loop after the
                component has acquired an owner loop.
            NetworkRuntimeError: If startup would wait on the caller's own
                active shutdown handler or shutdown task, or shutdown has no
                joinable owner while the component remains STOPPING.
            OSError: If server or receiver socket setup, bind, or listen fails.
                TCP client connection failures are reported by supervision.
            asyncio.CancelledError: If the startup caller is cancelled, subject
                to the dispatch-mode barrier rules above.
            Exception: If a joined shutdown or backend startup/publication step
                fails; the original failure propagates.
        """
        raise NotImplementedError

    async def stop(self) -> None:
        """
        Stop the component lifecycle.

        Implementations must be safe to call repeatedly. Once ``stop()``
        returns to an external caller, owned background tasks and transport
        resources have finished cleanup. A call from an active handler or its
        awaited child can defer terminal publication until that handler unwinds;
        a later external stop joins that completion.

        Cancelling the owning caller waits for safe cleanup when an INLINE
        handler is active. Cancelling a caller joining another owner's still
        pending waiter stays local. Neither cancels the shared shutdown.

        Raises:
            RuntimeError: If called from a different event loop after the
                component has acquired an owner loop.
            asyncio.CancelledError: If this caller is cancelled, after any
                required owner cleanup reaches its safe completion point.
            Exception: If backend cleanup or terminal publication fails. Shared
                stop waiters observe the cleanup failure rather than another
                caller's cancellation.
        """
        raise NotImplementedError

    async def __aenter__(self: _TManagedTransport) -> _TManagedTransport:
        """Start the component and return ``self`` for use as a context variable."""
        raise NotImplementedError

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop the component unconditionally, regardless of any exception."""
        raise NotImplementedError
