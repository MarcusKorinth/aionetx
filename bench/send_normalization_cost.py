#!/usr/bin/env python3
"""Compare normalization call costs in paired blocks; no network I/O is measured."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import statistics
import timeit
from pathlib import Path
from typing import Any

from send_path_baseline import CASES, REPO_ROOT, git_output, make_payload, positive_int

from aionetx.implementations.asyncio_impl._send_payload import snapshot_send_payload


def run(args: argparse.Namespace) -> dict[str, Any]:
    results = []
    for case in args.cases:
        payload, expected = make_payload(case, args.payload_size)
        conversions = {"reference": bytes, "snapshot": snapshot_send_payload}
        for conversion in conversions.values():
            if conversion(payload) != expected:
                raise RuntimeError(f"Normalization content mismatch for {case}")
        timers = {
            name: timeit.Timer(
                "normalize(payload)", globals={"normalize": conversion, "payload": payload}
            )
            for name, conversion in conversions.items()
        }
        for timer in timers.values():
            timer.timeit(number=min(args.iterations, 1000))
        pairs = []
        for pair in range(args.pairs):
            order = ("reference", "snapshot") if pair % 2 == 0 else ("snapshot", "reference")
            values = {
                name: timers[name].timeit(number=args.iterations) * 1e9 / args.iterations
                for name in order
            }
            delta = values["snapshot"] - values["reference"]
            pairs.append(
                {
                    "pair": pair + 1,
                    "order": list(order),
                    "reference_nanoseconds_per_call": values["reference"],
                    "snapshot_nanoseconds_per_call": values["snapshot"],
                    "delta_nanoseconds_per_call": delta,
                    "delta_percent": delta * 100 / values["reference"],
                }
            )
        results.append(
            {
                "case": case,
                "pairs": pairs,
                "medians": {
                    key: statistics.median(pair[key] for pair in pairs)
                    for key in pairs[0]
                    if key not in ("pair", "order")
                },
            }
        )
    source_hash = hashlib.sha256()
    for path in sorted((REPO_ROOT / "src" / "aionetx").rglob("*.py")):
        source_hash.update(path.relative_to(REPO_ROOT).as_posix().encode())
        source_hash.update(b"\0")
        source_hash.update(path.read_bytes())
        source_hash.update(b"\0")
    return {
        "benchmark": "send-normalization-cost",
        "measurement": "normalization-only; no send throughput or allocation measurement",
        "context": {
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "revision": git_output("rev-parse", "HEAD"),
            "worktree_dirty": bool(git_output("status", "--porcelain")),
            "source_sha256": source_hash.hexdigest(),
            "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "fixture_script_sha256": hashlib.sha256(
                Path(__file__).with_name("send_path_baseline.py").read_bytes()
            ).hexdigest(),
            "gc_disabled_during_blocks": True,
        },
        "settings": vars(args),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload-size", type=positive_int, default=64)
    parser.add_argument("--iterations", type=positive_int, default=20000)
    parser.add_argument("--pairs", type=positive_int, default=10)
    parser.add_argument(
        "--cases",
        nargs="+",
        choices=CASES,
        default=["bytes", "bytearray", "bytes-view", "partial-bytes-view"],
    )
    parser.add_argument("--json", action="store_true")
    result = run(parser.parse_args())
    if result["settings"]["json"]:
        print(json.dumps(result, sort_keys=True))
    else:
        print(result["measurement"])
        for row in result["results"]:
            print(f"{row['case']}: {row['medians']}")
        print("Delta is snapshot minus bytes(); positive values mean a slower snapshot call.")
        print("Use --json for every paired block and environment metadata.")


if __name__ == "__main__":
    main()
