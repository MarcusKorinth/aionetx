# Benchmark Harnesses

This directory contains small local measurement tools for contributors. They
are not part of the public API, do not define performance guarantees, and
should not be used as CI thresholds.

## TCP Event Delivery Baseline

Run the TCP event-delivery baseline before and after changes that affect event
dispatch, receive loops, queueing, or backpressure behavior:

```bash
python bench/event_delivery_baseline.py --json
```

The script starts a local loopback TCP server, sends a configurable number of
fixed-size payloads, and reports local context plus observed metrics:

- Python version, implementation, platform, and event-loop class
- dispatch mode and backpressure policy
- payload count, payload size, and queue capacity
- elapsed time and throughput
- received bytes and payload event count
- dispatcher counters, including queue peak and backpressure drops

Example commands:

```bash
python bench/event_delivery_baseline.py
python bench/event_delivery_baseline.py --payload-count 5000 --payload-size 512 --json
python bench/event_delivery_baseline.py --backpressure-policy drop_newest --max-pending-events 8 --handler-delay-seconds 0.001
```

Use the output for same-machine before/after comparisons. Results depend on
the local OS, Python build, event-loop policy, CPU load, and transport settings.
Do not compare the numbers as cross-platform claims.

## TCP and UDP Send Baseline

The send baseline invokes the library's `AsyncioTcpConnection.send()` and
`AsyncioUdpSender.send()` methods with bytes, bytearray, and memoryview inputs:

```bash
python bench/send_path_baseline.py --json
python bench/send_path_baseline.py --profile sink --payload-size 16384 --payload-count 10000 --json
python bench/send_path_baseline.py --profile loopback --protocol udp --cases bytes bytes-view strided-view --json
```

`loopback` uses real local sockets and reports throughput only after validating
the delivered byte count and CRC32. UDP also validates every datagram's content
and count. Each bounded UDP batch waits for its receive checkpoint; missing
datagrams fail the run at the timeout instead of producing a throughput result.
TCP checks the byte stream; send calls do not imply TCP message boundaries.
Startup and shutdown are outside the timed interval, while receiver validation
and UDP checkpoints are inside it. A validated UDP priming datagram initializes
the lazy sender before timing and is excluded from reported counts and CRC32.

`sink` replaces the TCP writer and UDP socket I/O with an instrumented discard
sink. The actual send methods still validate and normalize inputs. Each sample
reports untraced call time and a separate `tracemalloc` pass's peak traced bytes
over the same number of calls. This isolates send-path costs from socket and
receiver allocations, but still includes method dispatch, validation, counters,
and the UDP target cache. It does not measure network throughput. Payload setup
and a content check happen before measurement; the timed sink counts accepted
calls and bytes without copying or retaining the payload.

Both profiles disable the TCP drain timeout to expose normalization costs;
the library's default timeout is 30 seconds. UDP uses a numeric IPv4 target.
Cases cover mutable views, readonly views over mutable storage, full and partial
bytes-backed views, strided views, byte casts, and multidimensional views.
Inputs remain unchanged during each run; this is a performance measurement,
not an ownership or cancellation contract test.

Use `--payload-size`, `--payload-count`, `--warmup`, and `--repeats` for
same-machine comparisons. `--cases`, `--profile`, and `--protocol` select a
smaller run. `--udp-batch-size` defaults to 8 and is further capped at 32 KiB of
payload per batch (at least one datagram). `--timeout-seconds` bounds each
loopback transfer. JSON contains every sample, medians, settings, Python
and platform details, the event-loop class, Git revision, worktree status, and
a SHA256 of the sorted library Python paths and contents, and the benchmark
script's SHA256.
Keep the environment and arguments fixed for before/after runs. Small changes
in these local measurements are not performance guarantees or CI thresholds.

The [Windows send-path measurements](results/send_path_2026_12_14_windows.md)
record the full-view allocation change, controls, timing limitations, and
commands; the linked CSV retains every measured timing and peak sample.

## Normalization Cost Diagnostic

An optional diagnostic compares `bytes(payload)` with the current
`snapshot_send_payload(payload)` helper in the same process:

```bash
python bench/send_normalization_cost.py --payload-size 64 --iterations 200000 --pairs 10 --json
python bench/send_normalization_cost.py --payload-size 61440 --iterations 40000 --pairs 10 --json
```

Each pair alternates which conversion runs first. Output retains every pair's
nanoseconds per call, medians, and the snapshot-minus-reference delta. Positive
deltas mean the helper took longer. `timeit` disables garbage collection during
each block. Payload fixtures match the send baseline; `--cases` can select other
buffer shapes. Metadata records the library, diagnostic, and fixture hashes.

This compares normalization calls on the current source, not a checkout of the
previous implementation. It measures neither actual sends nor allocations.
Use it to inspect guard overhead alongside the send baseline, without treating
its results as network throughput or a performance threshold.
