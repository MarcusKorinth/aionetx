# Platform Notes

This document records platform-specific behaviour that differs from the
cross-platform defaults assumed elsewhere in aionetx.

---

## TCP/UDP bind reuse and exclusivity

### Linux / macOS

Ordinary TCP/UDP listeners use the platform default bind behavior. Multicast
receivers opt into address reuse because joining the same multicast group/port
from multiple sockets is a normal multicast use case.

### Windows

On Windows, `SO_REUSEADDR` has stronger semantics: it allows **any** process
(including a malicious one) to bind to the same port, even if another process
is already listening. This is a known security concern documented in the
[Windows socket documentation](https://learn.microsoft.com/en-us/windows/win32/winsock/using-so-reuseaddr-and-so-exclusiveaddruse).

The safe Windows alternative is `SO_EXCLUSIVEADDRUSE`, which prevents port
hijacking while still allowing `TIME_WAIT` reuse.

**Current state:** aionetx uses safer platform-conditional bind setup through
`configure_listener_bind_socket(...)`:

- ordinary Windows listeners prefer `SO_EXCLUSIVEADDRUSE` when the option is
  available
- multicast receivers pass `allow_address_reuse=True` and use `SO_REUSEADDR`
  because multicast membership needs reuse semantics
- multicast receivers additionally attempt `SO_REUSEPORT` where the platform
  exposes it, suppressing unsupported-kernel failures

**Affected components:**

| File | Class |
|------|-------|
| `src/aionetx/implementations/asyncio_impl/asyncio_multicast_receiver.py` | `AsyncioMulticastReceiver` |
| `src/aionetx/implementations/asyncio_impl/asyncio_udp_receiver.py` | `AsyncioUdpReceiver` |
| `src/aionetx/implementations/asyncio_impl/runtime_utils.py` | `configure_listener_bind_socket` |

---

## Async UDP I/O and polling fallback

aionetx's UDP receive and send paths prefer the event loop's
`sock_recvfrom()` / `sock_sendto()` awaitables. Both built-in selector loops
and the Windows `ProactorEventLoop` provide these APIs on Python 3.11 and
newer, covering every supported Python version. The default Windows loop
therefore uses native asynchronous datagram I/O. See the
[Python 3.11 socket I/O reference](https://docs.python.org/3.11/library/asyncio-eventloop.html#working-with-socket-objects-directly).

### Fallback behaviour

When a loop lacks these callable methods, aionetx falls back
to calling `socket.recvfrom()` / `socket.sendto()` directly on the
non-blocking socket and awaits `asyncio.sleep()` on each `BlockingIOError`
with exponential backoff.

Backoff envelope (from
`_WOULD_BLOCK_INITIAL_DELAY_SECONDS` / `_WOULD_BLOCK_MAX_DELAY_SECONDS`
in `_asyncio_datagram_receiver_base.py` and `asyncio_udp_sender.py`):

| Parameter        | Value       |
|------------------|-------------|
| Initial delay    | **0.5 ms**  |
| Maximum delay    | **20 ms**   |
| Growth           | Exponential (×2 per retry, capped at max) |

Repeated polling retries increase the requested delay to 20 ms. Event-loop
scheduling can add further delay. Built-in selector and proactor loops avoid
this polling backoff by using their native datagram awaitables.

### How to detect fallback is active

Both components emit a single `WARNING` log line on first use of the
fallback per instance (rate-limited to once per 5 minutes per
`connection_id` at the module level):

- Receiver:
  `"<name> is using recvfrom() fallback polling because the event loop does not expose sock_recvfrom()."`
- Sender:
  `"AsyncioUdpSender is using sendto() fallback polling because the event loop does not expose sock_sendto()."`

Set the `aionetx.implementations.asyncio_impl` logger (or the project root
logger) to at least `WARNING` to see these messages. See
[`logging.md`](logging.md).

### Loop selection

Use the platform default unless the application needs a particular loop
implementation. Switching the Windows loop is unnecessary for these datagram
APIs. If a custom loop triggers the fallback warning, check whether it provides
`sock_recvfrom()` and `sock_sendto()` before choosing another implementation.

Event-loop policies are deprecated from Python 3.14. For explicit loop
selection, use `asyncio.Runner(loop_factory=...)` on supported Python versions.
See the [Python policy reference](https://docs.python.org/3.14/library/asyncio-policy.html).

### Implications for timing-sensitive use cases

For low-latency test rigs in timing-sensitive or regulated environments (for
example hardware-in-the-loop setups, CAN/LIN bridging, or protocol
simulators), profile on the exact platform and event-loop policy you will
deploy. See [`timing_and_latency.md`](timing_and_latency.md) for the overall
timing envelope aionetx targets and explicitly does not guarantee.

## Oversized UDP and multicast datagrams

`receive_buffer_size` limits the bytes returned by one receive operation. If a
datagram exceeds that size, behavior depends on the socket and event loop:

- On the Windows selector loop, and when native Windows `recvfrom()` is used
  by the polling fallback, an oversized datagram raises `WSAEMSGSIZE` (10040).
  aionetx drops that datagram, emits `NetworkErrorEvent`, and continues receiving
  in `RUNNING`. Other socket receive failures still stop the receiver.
- The Windows proactor loop and Unix selector loops can return a truncated
  prefix instead. aionetx delivers that prefix in `BytesReceivedEvent`; the
  receive API provides no truncation flag, so no size-error event is emitted.

The remainder of an oversized UDP datagram is discarded and cannot be read in
a later receive operation. See the
[Windows `recvfrom()` contract](https://learn.microsoft.com/en-us/windows/win32/api/winsock/nf-winsock-recvfrom).
Applications that need complete datagrams should configure a buffer large
enough for their largest expected datagram. The default 65535-byte buffer
accommodates the maximum IPv4 UDP payload.
