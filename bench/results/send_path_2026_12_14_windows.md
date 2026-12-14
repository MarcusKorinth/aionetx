# Send payload measurements, 2026-12-14

These local measurements support removing the library's payload copy for full
contiguous views over immutable bytes. They do not establish a network
throughput improvement or define a performance guarantee.

## Context

- CPython 3.13.5, Windows 11 build 26300, `ProactorEventLoop`.
- Original production source: `be0f5dc3982cc017238332df5164151baa1b0aad`.
- Both stages used that Git revision with working-tree changes. Before had
  unchanged production files; after included this change's payload helper.
  The source hashes below identify the measured Python file paths and bytes.
- Benchmark SHA256:
  `c53069ea071cb5fc5496be0a8edb3cf6eb540710ad28d31ee86ea8f44d6b7c50`.
- Before source SHA256:
  `add6d2b7d67c0ea92355f47e57827c377e93cafba492a9e95ba65471a4de3c8b`.
- After source SHA256:
  `34cd0878d2b87836fd74aed691f4e7fef65789500b71947485f5a59fbeed4da2`.

The [CSV](send_path_2026_12_14_windows.csv) contains all 108 comparisons:
both profiles, both protocols, nine input cases, and three payload sizes.
It records every timing and allocation-peak sample, medians, validated byte
counts, and loopback checksums. Timing samples are seconds; allocation peaks
are bytes. Empty peak fields identify untraced loopback runs.

## Reproduction

Copy `bench/send_path_baseline.py` from this change into `bench/` of a checkout
of the original production revision, then use the same script with the revised
source. The script imports `src/` from its own checkout. Keep Python and the
arguments fixed. These commands show the 61440-byte case; repeat with
`--payload-size 64` and `--payload-size 4096` for the other sizes:

```bash
python bench/send_path_baseline.py --profile sink --payload-size 61440 --payload-count 10000 --warmup 1 --repeats 5 --json
python bench/send_path_baseline.py --profile loopback --payload-size 61440 --payload-count 400 --warmup 1 --repeats 3 --json
```

TCP drain timeouts were disabled. UDP used numeric IPv4 targets and a configured
batch of eight, capped to a 32768-byte batch budget; 61440-byte datagrams used
one send per receive checkpoint. Sender startup and a validated UDP priming
datagram occurred before loopback timing. Each sink sample timed calls without
tracing, then ran a separate allocation measurement over the same call count.

## Full bytes-backed views

Median sink measurements for the `bytes-view` case:

| Protocol | Payload bytes | Peak before | Peak after | ns/send before | ns/send after |
| --- | ---: | ---: | ---: | ---: | ---: |
| TCP | 64 | 760 | 760 | 451 | 620 |
| UDP | 64 | 1057 | 960 | 1133 | 1467 |
| TCP | 4096 | 4765 | 760 | 537 | 525 |
| UDP | 4096 | 5089 | 960 | 1285 | 1820 |
| TCP | 61440 | 62117 | 764 | 1828 | 1013 |
| UDP | 61440 | 62437 | 964 | 3118 | 1521 |

At 61440 bytes, the traced payload-sized peak disappears for full immutable
views. Exact bytes keep their existing low peak. Bytearray and partial-view
controls retain peaks of 62117 bytes for TCP and 62437 bytes for UDP, because
their snapshot copies remain necessary.

Small inputs still pay the ownership guards, which can outweigh a small copy.
Loopback timing also moved across unchanged controls; these runs support an
allocation reduction, not a general latency or throughput claim. The transport
and operating system can still buffer or copy data after normalization.

## Paired normalization cost

A same-process diagnostic alternated the order of `bytes(payload)` and the
current helper across ten pairs. It used the same environment and revised
source hash above, with diagnostic SHA256
`c0890df25c595653e270eba6b86ae996ba4ae62b2cb4d9a8c04000086a67d086`.
The [paired CSV](send_normalization_2026_12_14_windows.csv) retains every block.

```bash
python bench/send_normalization_cost.py --payload-size 64 --iterations 200000 --pairs 10 --json
python bench/send_normalization_cost.py --payload-size 61440 --iterations 40000 --pairs 10 --json
```

Median paired change in nanoseconds per normalization call, rounded to the
nearest nanosecond; positive values mean the helper took longer:

| Input | 64 bytes | 61440 bytes |
| --- | ---: | ---: |
| Exact bytes | -27 | -24 |
| Bytearray | +82 | +99 |
| Full bytes view | +79 | -1469 |
| Partial bytes view | +142 | +350 |

This isolates a real guard cost for small or copied inputs and a reduced
normalization cost for large full immutable views. It measures conversion calls
on the revised source, not send latency or an earlier source checkout. It is
separate from the actual-send allocation and loopback measurements above.
