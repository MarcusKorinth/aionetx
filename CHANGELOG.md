# Changelog

All notable user-visible changes to `aionetx` are documented in this file.

## [Unreleased]

### Added

- `DispatcherRuntimeStats.worker_failed` reports background worker failure for
  the current dispatcher run.

### Changed

- Corrected Windows UDP guidance: built-in selector and proactor loops use
  native datagram awaitables; polling applies to loops that lack those methods.

### Fixed

- UDP senders now resolve hostname targets asynchronously to IPv4 and cache
  the last resolved target, avoiding blocking lookups and Windows send errors.
  See the [UDP hostname migration note](docs/breaking_changes/2026-12-13_udp_hostname_resolution.md).
- UDP and multicast receivers now report oversized-datagram receive errors
  without stopping, so later datagrams can still be received.

- Dispatcher worker failures are now retrieved and logged. Normal background
  emissions fail explicitly until restart, and queued or blocked callers are
  released instead of hanging or silently switching to inline delivery.
  See the [worker failure migration note](docs/breaking_changes/2026-12-13_dispatcher_worker_failure.md).

## [0.1.0] - 2026-07-05

Initial public alpha release.

### Added

- asyncio-first TCP client and server transport primitives
- UDP sender, UDP receiver, and IPv4 multicast receiver primitives
- explicit lifecycle events, event delivery settings, and backpressure policies
- bounded TCP send flushes with configurable per-connection send timeouts
- optional TCP client reconnect and heartbeat support
- `DispatcherRuntimeStats` as the public diagnostics snapshot type for managed
  TCP, UDP, and multicast receiver dispatcher counters
- `bench/event_delivery_baseline.py` as a local, non-contractual TCP
  event-delivery baseline harness for contributor before/after measurements
- `docs/lifecycle.md` as the public stop-during-state and caller-origin
  lifecycle reference
- tests, examples, typing metadata, and CI/release verification gates

### Changed

- require Python 3.11 or newer
- Documentation now distinguishes possible future narrow TCP `ssl=` /
  `ssl.SSLContext` transport wiring from higher-layer authentication,
  certificate-management, DTLS, service-mesh, and application-security scope.

### Fixed

- README and reconnect heartbeat example wording now describe heartbeat bytes
  as advisory application-level probes, not built-in peer-health detection.
- Dispatcher documentation now describes the `emit_and_wait()` stop/drop
  `RuntimeError` path for completion-barrier callers.
- TCP connections now wait for opened-event handlers before starting reads,
  preserving per-connection event ordering across dispatch modes.
- TCP close and stop paths now defer handler-origin terminal events until the
  active same-connection handler has returned.
- TCP client/server stop paths and connection close paths now preserve deferred
  terminal publication when an external caller is cancelled while an inline
  bytes handler is still active.
- TCP server `stop()` now joins an active handler-origin deferred stop waiter
  even after lifecycle state has reached `STOPPED`, so overlapping callers do
  not return before terminal publication and dispatcher shutdown finish.
- TCP servers now suppress stale `RUNNING` lifecycle publication when a
  `STARTING` lifecycle handler stops startup.
- UDP receivers now preserve deferred stop publication when stop originates
  from a handler or when an external stop caller is cancelled.
- UDP and multicast receivers now abort startup when a STARTING lifecycle
  handler stops the receiver, preventing stale socket or running state.
- TCP clients now suppress stale RUNNING lifecycle publication when a
  STARTING lifecycle handler stops the client.
- TCP and datagram deferred-close failure paths now retrieve deferred waiter
  exceptions before re-raising, avoiding asyncio unretrieved-future shutdown
  warnings while preserving the original close-publication error.
