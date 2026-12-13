"""
Public runtime diagnostic snapshot types.

Diagnostics expose operational counters for managed transports without making
the underlying dispatcher implementation part of the public API.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DispatcherRuntimeStats:
    """
    Point-in-time dispatcher diagnostics for one managed transport.

    Counters and queue_peak are cumulative since the owning transport was
    constructed. queue_depth and worker_failed describe the current runtime.

    Attributes:
        emit_calls_total: Total number of event emission attempts observed.
        enqueued_total: Events accepted into the background dispatcher queue.
        handler_dispatch_attempts_total: Attempts to invoke the event handler.
        handler_failures_total: Handler invocations that raised.
        inline_fallback_total: Background-mode events delivered inline because
            no worker could be used for that emission.
        dropped_backpressure_oldest_total: Events evicted by ``DROP_OLDEST``.
        dropped_backpressure_newest_total: Events rejected by ``DROP_NEWEST``.
        dropped_stop_phase_total: Background-mode events ignored after
            dispatcher shutdown started, plus queued payload events cleared
            when their resource closes during terminal cleanup.
        queue_depth: Current queued event count.
        queue_peak: Highest queued event count observed so far.
        worker_failed: Whether the background worker failed during its current
            run. Cleared when an explicit start creates the next worker; stop
            does not clear a recorded failure.
    """

    emit_calls_total: int
    enqueued_total: int
    handler_dispatch_attempts_total: int
    handler_failures_total: int
    inline_fallback_total: int
    dropped_backpressure_oldest_total: int
    dropped_backpressure_newest_total: int
    dropped_stop_phase_total: int
    queue_depth: int
    queue_peak: int
    worker_failed: bool = False


__all__ = ("DispatcherRuntimeStats",)
