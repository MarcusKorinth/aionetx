# Changelog

All notable user-visible changes to `aionetx` are documented in this file.

## [Unreleased]

### Added

- A local TCP/UDP send benchmark with validated loopback delivery and separate
  call-cost/allocation measurements across bytes-like payload shapes.
- `DispatcherRuntimeStats.worker_failed` reports background worker failure for
  the current dispatcher run.

### Changed

- TCP and UDP sends reuse full contiguous views over exact `bytes` without a
  payload copy. Mutable, partial, strided, and custom-conversion inputs retain
  their snapshot behavior and accepted payload shapes.
- Public settings dataclasses now require keyword arguments. See the
  [settings migration note](docs/breaking_changes/2026-12-13_keyword_only_settings.md)
  for positional constructor and class-pattern changes.
- Documented how startup cancellation differs between INLINE and BACKGROUND
  delivery while a STARTING handler is active.
- Corrected Windows UDP guidance: built-in selector and proactor loops use
  native datagram awaitables; polling applies to loops that lack those methods.
- Documented that a TCP send timeout leaves delivery uncertain and may leave
  bytes queued; repeated sends can grow the write buffer or duplicate payloads.

### Fixed

- UDP and multicast startup now finishes cleanup when a RUNNING handler stops
  the receiver before opened-event delivery, avoiding an indefinite wait.
- TCP server stop planning now handles owner reentry, fully stopped no-op
  calls, and recovery from `STOPPING`. Cancelled UDP and multicast stop owners
  now wait for active inline handlers like TCP transports; see the
  [cancellation migration note](docs/breaking_changes/2026-12-13_datagram_stop_cancellation.md).
- Components and connections now retain deferred shutdown tasks and join them
  from external stop or close calls, including after publication waiters settle.
- TCP teardown now logs socket errors, including peer resets, as rate-limited
  warnings instead of unexpected-error tracebacks.
- Fail-fast TCP connect failures now report no next retry delay and leave the
  reconnect backoff unchanged.
- TCP readiness waiters now reject never-started components immediately and
  retain the original connect failure when a stopped client reports an error.
  See the [startup ordering migration note](docs/breaking_changes/2026-12-12_readiness_requires_start.md).
- Managed transports now wait for active shutdown before restarting. Restart
  requests from the same shutdown handler or its awaited child raise
  `NetworkRuntimeError` instead of racing cleanup or waiting on themselves.
  See the [startup coordination migration note](docs/breaking_changes/2026-12-13_start_during_shutdown.md).
- Dispatcher worker failures are now retrieved and logged. Normal background
  emissions fail explicitly until restart, and queued or blocked callers are
  released instead of hanging or silently switching to inline delivery.
  See the [worker failure migration note](docs/breaking_changes/2026-12-13_dispatcher_worker_failure.md).
- UDP senders now resolve hostname targets asynchronously to IPv4 and cache
  the last resolved target, avoiding blocking lookups and Windows send errors.
  See the [UDP hostname migration note](docs/breaking_changes/2026-12-13_udp_hostname_resolution.md).
- UDP and multicast receivers now report oversized-datagram receive errors
  without stopping, so later datagrams can still be received.
- TCP clients with reconnect disabled now publish peer-initiated connection
  close events before terminal lifecycle events and dispatcher shutdown.
- TCP close publication now detects dispatcher rejection, so a dropped close
  event can be retried instead of being marked as published.
- Managed transport shutdown now publishes terminal events after successful
  cleanup when the owning caller is cancelled. Overlapping callers observe the
  cleanup result instead of inheriting the owner's cancellation.
- TCP server broadcasts reject invalid payload types before sending or closing
  any recipient, including when no connections are registered.

## [0.1.0] - 2026-07-05

Initial public alpha release for Python 3.11 and newer.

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

[Unreleased]: https://github.com/MarcusKorinth/aionetx/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/MarcusKorinth/aionetx/releases/tag/v0.1.0
