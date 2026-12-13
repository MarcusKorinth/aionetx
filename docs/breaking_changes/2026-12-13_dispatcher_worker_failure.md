# Background dispatcher failures remain explicit until a new run

## Summary

The Unreleased dispatcher changes retain background worker failures instead
of silently falling back to inline delivery.

## Before

After a worker task failed, later emissions could observe a missing worker and
run handlers inline. The worker failure was not retained in runtime diagnostics.

## After

The failure is retrieved and logged. Normal background emissions raise
`RuntimeError` with the worker failure as their cause. Queued completion
barriers and blocked producers are released rather than left waiting.

`dispatcher_runtime_stats.worker_failed` records the failure. Stopping does not
clear it. An explicit new worker run clears the flag; counters and `queue_peak`
remain cumulative for the same component instance.

## Why

A failed background worker must not silently change which task invokes
application handlers. Callers need an observable failure and a consistent
shutdown outcome.

## Migration

Inspect the logged cause and runtime statistics when delivery fails. Repeating
emissions on the failed run does not restore background delivery.

Coordinate shutdown from outside the active handler. Handle any `stop()`
failure and establish that owned resources have finished cleanup before
starting another run. Shutdown after worker failure can itself raise; do not
ignore that outcome or blindly restart. Calling `start()` on a still-running
managed component remains a no-op, not a worker reset.

After safe shutdown, an explicit `start()` begins a new run. Treat the cleared
failure flag as run-specific; do not interpret retained counters as failures
from the new run alone.

## Scope

This applies to actual BACKGROUND dispatcher worker failure. Configured
handler-failure policies and documented inline terminal-cleanup paths retain
their behavior. A handled application exception does not necessarily mean the
worker failed.
