"""The send benchmark validates delivery before reporting measurements."""

import json
from pathlib import Path
import subprocess
import sys
import zlib


def test_send_benchmark_validates_every_profile_protocol_and_buffer_shape() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            str(root / "bench" / "send_path_baseline.py"),
            "--payload-count",
            "2",
            "--payload-size",
            "8",
            "--warmup",
            "0",
            "--repeats",
            "1",
            "--json",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    report = json.loads(result.stdout)
    assert report["benchmark"] == "send-path-baseline"
    assert report["context"]["event_loop"]
    for field in ("source_sha256", "benchmark_sha256"):
        assert len(report["context"][field]) == 64
        int(report["context"][field], 16)
    cases = report["settings"]["cases"]
    observed = {(row["profile"], row["protocol"], row["case"]) for row in report["results"]}
    assert observed == {
        (profile, protocol, case)
        for profile in ("loopback", "sink")
        for protocol in ("tcp", "udp")
        for case in cases
    }
    expected_checksum = zlib.crc32(bytes(range(8)) * 2)
    for row in report["results"]:
        assert len(row["samples"]) == 1
        sample = row["samples"][0]
        if row["profile"] == "loopback":
            assert sample["send_calls"] == 2
            assert sample["bytes_received"] == 16
            assert sample["crc32"] == expected_checksum
            if row["protocol"] == "udp":
                assert sample["received_datagrams"] == 2
        else:
            # One validation call, followed by separate timing and tracing passes.
            assert sample["validated_send_calls"] == 5
            assert sample["validated_bytes"] == 40


def test_normalization_diagnostic_records_alternating_pairs() -> None:
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            str(root / "bench" / "send_normalization_cost.py"),
            "--payload-size",
            "8",
            "--iterations",
            "20",
            "--pairs",
            "2",
            "--json",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    report = json.loads(result.stdout)
    assert report["benchmark"] == "send-normalization-cost"
    assert {row["case"] for row in report["results"]} == {
        "bytes",
        "bytearray",
        "bytes-view",
        "partial-bytes-view",
    }
    for row in report["results"]:
        assert [pair["order"] for pair in row["pairs"]] == [
            ["reference", "snapshot"],
            ["snapshot", "reference"],
        ]
