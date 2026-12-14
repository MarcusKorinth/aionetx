#!/usr/bin/env python3
"""Local send-path measurements; these are not performance guarantees or CI gates."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import platform
import socket
import statistics
import subprocess
import sys
import tracemalloc
import zlib
from pathlib import Path
from time import perf_counter
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aionetx.api.bytes_like import BytesLike  # noqa: E402
from aionetx.api.connection_lifecycle import ConnectionRole  # noqa: E402
from aionetx.api.event_delivery_settings import (  # noqa: E402
    EventDeliverySettings,
    EventDispatchMode,
)
from aionetx.api.udp import UdpSenderSettings  # noqa: E402
from aionetx.implementations.asyncio_impl.asyncio_tcp_connection import (  # noqa: E402
    AsyncioTcpConnection,
)
from aionetx.implementations.asyncio_impl.asyncio_udp_sender import (  # noqa: E402
    AsyncioUdpSender,
)
from aionetx.implementations.asyncio_impl.event_dispatcher import (  # noqa: E402
    AsyncioEventDispatcher,
)


CASES = (
    "bytes",
    "bytearray",
    "mutable-view",
    "readonly-mutable-view",
    "bytes-view",
    "strided-view",
    "byte-cast-view",
    "multidimensional-view",
    "partial-bytes-view",
)


def make_payload(case: str, size: int) -> tuple[BytesLike, bytes]:
    expected = (bytes(range(256)) * ((size + 255) // 256))[:size]
    mutable = bytearray(expected)
    payloads: dict[str, BytesLike] = {
        "bytes": expected,
        "bytearray": mutable,
        "mutable-view": memoryview(mutable),
        "readonly-mutable-view": memoryview(mutable).toreadonly(),
        "bytes-view": memoryview(expected),
        "strided-view": memoryview(bytearray(value for b in expected for value in (b, 0)))[::2],
        "byte-cast-view": memoryview(expected).cast("b").cast("B"),
        "multidimensional-view": memoryview(expected).cast("B", shape=(1, size)),
        "partial-bytes-view": memoryview(expected + b"_")[:size],
    }
    return payloads[case], expected


class SinkWriter:
    """Discard writes without a socket, receiver, or payload-sized allocation."""

    def __init__(self) -> None:
        self.calls = 0
        self.bytes_written = 0
        self.validate: bytes | None = None

    def write(self, data: BytesLike) -> None:
        if self.validate is not None and bytes(data) != self.validate:
            raise RuntimeError("Sink received different payload bytes")
        self.calls += 1
        self.bytes_written += data.nbytes if isinstance(data, memoryview) else len(data)

    async def drain(self) -> None:
        pass

    def get_extra_info(self, name: str) -> Any:
        return ("127.0.0.1", 1) if name in ("sockname", "peername") else None

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


class SinkUdpSender(AsyncioUdpSender):
    def __init__(self, sink: SinkWriter) -> None:
        super().__init__(UdpSenderSettings(default_host="127.0.0.1", default_port=1))
        self.sink = sink

    def _ensure_socket(self) -> Any:
        return self.sink

    async def _send_nonblocking(self, sock: Any, payload: bytes, target: tuple[str, int]) -> None:
        self.sink.write(payload)


class NoopHandler:
    async def on_event(self, event: Any) -> None:
        pass


async def make_connection(reader: asyncio.StreamReader, writer: Any) -> AsyncioTcpConnection:
    dispatcher = AsyncioEventDispatcher(
        NoopHandler(),
        EventDeliverySettings(dispatch_mode=EventDispatchMode.INLINE),
        logging.getLogger("send-benchmark"),
    )
    connection = AsyncioTcpConnection(
        "client:send-benchmark",
        ConnectionRole.CLIENT,
        reader,
        writer,
        dispatcher,
        4096,
        send_timeout_seconds=None,
    )
    await connection.start()
    return connection


async def send_many(sender: Any, payload: BytesLike, count: int) -> None:
    for _ in range(count):
        await sender.send(payload)


async def sink_sample(
    protocol: str, payload: BytesLike, expected: bytes, count: int
) -> dict[str, Any]:
    sink = SinkWriter()
    sender = (
        await make_connection(asyncio.StreamReader(), sink)
        if protocol == "tcp"
        else SinkUdpSender(sink)
    )
    try:
        # Validate outside both measurements, and prime UDP's numeric-target cache.
        sink.validate = expected
        await sender.send(payload)
        sink.validate = None
        started = perf_counter()
        await send_many(sender, payload, count)
        duration = perf_counter() - started
        tracemalloc.start()
        try:
            await send_many(sender, payload, count)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        if sink.calls != 1 + 2 * count or sink.bytes_written != (1 + 2 * count) * len(expected):
            raise RuntimeError("Sink call/byte count mismatch")
        return {
            "duration_seconds": duration,
            "nanoseconds_per_send": duration * 1e9 / count,
            "traced_peak_bytes": peak,
            "validated_send_calls": sink.calls,
            "validated_bytes": sink.bytes_written,
        }
    finally:
        await (sender.close() if protocol == "tcp" else sender.stop())


async def tcp_sample(
    payload: BytesLike, expected: bytes, args: argparse.Namespace
) -> dict[str, Any]:
    accepted = asyncio.get_running_loop().create_future()
    server = await asyncio.start_server(
        lambda reader, writer: accepted.set_result((reader, writer)),
        "127.0.0.1",
        0,
    )
    connection = None
    peer_writer = None
    receiver = None
    total = args.payload_count * len(expected)

    async def receive(reader: asyncio.StreamReader) -> tuple[int, int]:
        received, checksum = 0, 0
        while received < total:
            data = await reader.read(min(65536, total - received))
            if not data:
                raise RuntimeError(f"TCP EOF after {received}/{total} bytes")
            received += len(data)
            checksum = zlib.crc32(data, checksum)
        return received, checksum

    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.sockets[0].getsockname()[1]
        )
        connection = await make_connection(reader, writer)
        peer_reader, peer_writer = await accepted
        receiver = asyncio.create_task(receive(peer_reader))
        started = perf_counter()
        async with asyncio.timeout(args.timeout_seconds):
            await send_many(connection, payload, args.payload_count)
            received, checksum = await receiver
        duration = perf_counter() - started
        return network_metrics(duration, received, checksum, expected, args)
    finally:
        if receiver is not None:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        if connection is not None:
            await connection.close()
        if peer_writer is not None:
            peer_writer.close()
            await peer_writer.wait_closed()
        server.close()
        await server.wait_closed()


async def udp_sample(
    payload: BytesLike, expected: bytes, args: argparse.Namespace
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    sender = AsyncioUdpSender(
        UdpSenderSettings(
            default_host="127.0.0.1",
            default_port=sock.getsockname()[1],
        )
    )
    changed = asyncio.Event()
    messages, received, checksum = 0, 0, 0

    async def receive() -> None:
        nonlocal messages, received, checksum
        for _ in range(args.payload_count):
            data = await loop.sock_recv(sock, 65536)
            if data != expected:
                raise RuntimeError("UDP datagram content mismatch")
            messages += 1
            received += len(data)
            checksum = zlib.crc32(data, checksum)
            changed.set()

    receiver = None
    batch_size = min(args.udp_batch_size, max(1, 32768 // len(expected)))
    try:
        # Initialize the lazy sender and validate one datagram before timing.
        async with asyncio.timeout(args.timeout_seconds):
            await sender.send(payload)
            if await loop.sock_recv(sock, 65536) != expected:
                raise RuntimeError("UDP priming datagram content mismatch")
        receiver = asyncio.create_task(receive())
        receiver.add_done_callback(lambda _: changed.set())
        started = perf_counter()
        async with asyncio.timeout(args.timeout_seconds):
            for offset in range(0, args.payload_count, batch_size):
                target = min(args.payload_count, offset + batch_size)
                await send_many(sender, payload, target - offset)
                while messages < target:
                    changed.clear()
                    if receiver.done():
                        await receiver
                    await changed.wait()
            await receiver
        duration = perf_counter() - started
        metrics = network_metrics(duration, received, checksum, expected, args)
        metrics["received_datagrams"] = messages
        return metrics
    finally:
        if receiver is not None:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        await sender.stop()
        sock.close()


def network_metrics(
    duration: float, received: int, checksum: int, expected: bytes, args: argparse.Namespace
) -> dict[str, Any]:
    expected_checksum = 0
    for _ in range(args.payload_count):
        expected_checksum = zlib.crc32(expected, expected_checksum)
    if received != args.payload_count * len(expected) or checksum != expected_checksum:
        raise RuntimeError("Delivered byte count/checksum mismatch")
    return {
        "duration_seconds": duration,
        "bytes_received": received,
        "crc32": checksum,
        "send_calls": args.payload_count,
        "throughput_bytes_per_second": received / duration,
    }


def git_output(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), *args],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unavailable"


async def run(args: argparse.Namespace) -> dict[str, Any]:
    results = []
    for profile in ("loopback", "sink") if args.profile == "all" else (args.profile,):
        for protocol in ("tcp", "udp") if args.protocol == "all" else (args.protocol,):
            for case in args.cases:
                payload, expected = make_payload(case, args.payload_size)

                async def sample() -> dict[str, Any]:
                    if profile == "sink":
                        return await sink_sample(protocol, payload, expected, args.payload_count)
                    return await (
                        tcp_sample(payload, expected, args)
                        if protocol == "tcp"
                        else udp_sample(payload, expected, args)
                    )

                for _ in range(args.warmup):
                    await sample()
                samples = [await sample() for _ in range(args.repeats)]
                medians = {
                    key: statistics.median(sample[key] for sample in samples)
                    for key in samples[0]
                    if key not in ("crc32",)
                }
                results.append(
                    {
                        "profile": profile,
                        "protocol": protocol,
                        "case": case,
                        "samples": samples,
                        "medians": medians,
                    }
                )
    source_hash = hashlib.sha256()
    for path in sorted((REPO_ROOT / "src" / "aionetx").rglob("*.py")):
        source_hash.update(path.relative_to(REPO_ROOT).as_posix().encode())
        source_hash.update(b"\0")
        source_hash.update(path.read_bytes())
        source_hash.update(b"\0")
    return {
        "benchmark": "send-path-baseline",
        "context": {
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "event_loop": type(asyncio.get_running_loop()).__name__,
            "revision": git_output("rev-parse", "HEAD"),
            "source_sha256": source_hash.hexdigest(),
            "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "worktree_dirty": bool(git_output("status", "--porcelain")),
        },
        "settings": {
            **vars(args),
            "tcp_send_timeout_seconds": None,
            "udp_effective_batch_size": min(
                args.udp_batch_size, max(1, 32768 // args.payload_size)
            ),
        },
        "results": results,
    }


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def warmup_count(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be finite and greater than zero")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload-count", type=positive_int, default=2000)
    parser.add_argument("--payload-size", type=positive_int, default=256)
    parser.add_argument(
        "--warmup", type=warmup_count, default=1, help="Unreported full runs per case"
    )
    parser.add_argument("--repeats", type=positive_int, default=5)
    parser.add_argument("--protocol", choices=("tcp", "udp", "all"), default="all")
    parser.add_argument("--profile", choices=("loopback", "sink", "all"), default="all")
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--udp-batch-size", type=positive_int, default=8)
    parser.add_argument("--timeout-seconds", type=positive_float, default=30.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.protocol in ("udp", "all") and args.payload_size > 65507:
        parser.error("UDP IPv4 payload size cannot exceed 65507 bytes")
    result = asyncio.run(run(args))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(
            json.dumps({key: value for key, value in result.items() if key != "results"}, indent=2)
        )
        for row in result["results"]:
            print(f"{row['profile']}/{row['protocol']}/{row['case']}: {row['medians']}")
        print("Use --json for every sample. Sink rates are call costs, not network throughput.")


if __name__ == "__main__":
    main()
