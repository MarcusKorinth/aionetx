"""Send completion leaves accepted payloads independent of caller-owned buffers."""

from __future__ import annotations

import asyncio
import socket
from array import array
from collections.abc import AsyncIterator, Iterator

import pytest

from aionetx.api.bytes_like import BytesLike
from aionetx.api.connection_lifecycle import ConnectionRole
from aionetx.api.udp import UdpSenderSettings
from aionetx.implementations.asyncio_impl.asyncio_tcp_connection import AsyncioTcpConnection
from aionetx.implementations.asyncio_impl.asyncio_udp_sender import AsyncioUdpSender
from tests.unit.test_asyncio_tcp_connection import _FakeWriter, make_dispatcher

pytestmark = pytest.mark.behavior_critical


@pytest.fixture(params=["bytearray", "memoryview", "readonly_memoryview", "strided_memoryview"])
def mutable_payload(request: pytest.FixtureRequest) -> tuple[bytearray, BytesLike]:
    if request.param == "strided_memoryview":
        backing = bytearray(b"p-a-y-l-o-a-d-")
        return backing, memoryview(backing)[::2]
    backing = bytearray(b"payload")
    if request.param == "bytearray":
        return backing, backing
    view = memoryview(backing)
    return backing, view.toreadonly() if request.param == "readonly_memoryview" else view


@pytest.fixture(params=["full_span", "typed", "multidimensional", "scalar", "sliced", "reversed"])
def immutable_view(request: pytest.FixtureRequest) -> tuple[memoryview, bytes]:
    backing = b"abcdefgh"
    if request.param == "typed":
        return memoryview(backing).cast("I"), backing
    if request.param == "multidimensional":
        return memoryview(backing).cast("B", shape=[2, 4]), backing
    if request.param == "scalar":
        return memoryview(backing).cast("Q", shape=[]), backing
    if request.param == "sliced":
        return memoryview(b"_payload_")[1:-1], b"payload"
    if request.param == "reversed":
        return memoryview(b"daolyap")[::-1], b"payload"
    return memoryview(backing)[:], backing


@pytest.fixture(params=["bytes", "bytearray", "view_of_bytes"])
def subclass_payload(request: pytest.FixtureRequest) -> tuple[BytesLike, bytes]:
    class ConvertingBytes(bytes):
        def __bytes__(self) -> bytes:
            return b"converted bytes"

    class ConvertingBytearray(bytearray):
        def __bytes__(self) -> bytes:
            return b"converted bytearray"

    if request.param == "bytes":
        return ConvertingBytes(b"raw bytes"), b"converted bytes"
    if request.param == "bytearray":
        return ConvertingBytearray(b"raw bytearray"), b"converted bytearray"
    return memoryview(ConvertingBytes(b"raw bytes")), b"raw bytes"


@pytest.fixture
async def connected_tcp(
    recording_event_handler,
) -> AsyncIterator[tuple[AsyncioTcpConnection, _FakeWriter]]:
    dispatcher = make_dispatcher(recording_event_handler)
    writer = _FakeWriter()
    connection = AsyncioTcpConnection(
        "client:payload-shape",
        ConnectionRole.CLIENT,
        asyncio.StreamReader(),
        writer,
        dispatcher,
        1024,
    )
    await dispatcher.start()
    await connection.start()
    try:
        yield connection, writer
    finally:
        await connection.close()
        await dispatcher.stop()


@pytest.fixture
def udp_receiver() -> Iterator[socket.socket]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        yield receiver


@pytest.fixture
async def udp_sender(udp_receiver: socket.socket) -> AsyncIterator[AsyncioUdpSender]:
    sender = AsyncioUdpSender(
        UdpSenderSettings(default_host="127.0.0.1", default_port=udp_receiver.getsockname()[1])
    )
    try:
        yield sender
    finally:
        await sender.stop()


async def test_successful_tcp_send_allows_buffer_reuse(
    recording_event_handler, mutable_payload: tuple[bytearray, BytesLike]
) -> None:
    backing, payload = mutable_payload
    dispatcher = make_dispatcher(recording_event_handler)
    writer = _FakeWriter()
    connection = AsyncioTcpConnection(
        "client:buffer-reuse",
        ConnectionRole.CLIENT,
        asyncio.StreamReader(),
        writer,
        dispatcher,
        1024,
    )
    await dispatcher.start()
    await connection.start()
    try:
        await connection.send(payload)
        backing[:] = b"x" * len(backing)

        assert writer.writes == [b"payload"]
    finally:
        await connection.close()
        await dispatcher.stop()


async def test_successful_udp_send_allows_buffer_reuse(
    mutable_payload: tuple[bytearray, BytesLike],
) -> None:
    backing, payload = mutable_payload
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        sender = AsyncioUdpSender(
            UdpSenderSettings(default_host="127.0.0.1", default_port=receiver.getsockname()[1])
        )
        try:
            await sender.send(payload)
            backing[:] = b"x" * len(backing)
            received, _ = await asyncio.wait_for(
                asyncio.get_running_loop().sock_recvfrom(receiver, 1024), timeout=1.0
            )

            assert received == b"payload"
        finally:
            await sender.stop()


async def test_tcp_timeout_keeps_queued_payload_independent_of_reused_buffer(
    recording_event_handler,
) -> None:
    class BufferedWriter(_FakeWriter):
        def __init__(self) -> None:
            super().__init__()
            self.release_drain = asyncio.Event()
            self.delivered: list[bytes] = []

        async def drain(self) -> None:
            await self.release_drain.wait()
            self.delivered.extend(self.writes)
            self.writes.clear()

    backing = bytearray(b"queued")
    dispatcher = make_dispatcher(recording_event_handler)
    writer = BufferedWriter()
    connection = AsyncioTcpConnection(
        "client:timeout-buffer-reuse",
        ConnectionRole.CLIENT,
        asyncio.StreamReader(),
        writer,
        dispatcher,
        1024,
        send_timeout_seconds=0.01,
    )
    await dispatcher.start()
    await connection.start()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await connection.send(backing)
        backing[:] = b"reused"
        assert writer.delivered == []

        writer.release_drain.set()
        await writer.drain()

        assert writer.delivered == [b"queued"]
    finally:
        writer.release_drain.set()
        await connection.close()
        await dispatcher.stop()


async def test_tcp_send_preserves_immutable_view_bytes_after_release(
    connected_tcp: tuple[AsyncioTcpConnection, _FakeWriter],
    immutable_view: tuple[memoryview, bytes],
) -> None:
    connection, writer = connected_tcp
    payload, expected = immutable_view

    await connection.send(payload)
    payload.release()

    assert [bytes(queued) for queued in writer.writes] == [expected]


async def test_udp_send_preserves_immutable_view_bytes(
    udp_sender: AsyncioUdpSender,
    udp_receiver: socket.socket,
    immutable_view: tuple[memoryview, bytes],
) -> None:
    payload, expected = immutable_view

    await udp_sender.send(payload)
    payload.release()
    received, _ = await asyncio.wait_for(
        asyncio.get_running_loop().sock_recvfrom(udp_receiver, 1024), timeout=1.0
    )

    assert received == expected


async def test_tcp_send_preserves_subclass_conversion_semantics(
    connected_tcp: tuple[AsyncioTcpConnection, _FakeWriter],
    subclass_payload: tuple[BytesLike, bytes],
) -> None:
    connection, writer = connected_tcp
    payload, expected = subclass_payload

    await connection.send(payload)
    if isinstance(payload, memoryview):
        payload.release()

    assert writer.writes == [expected]


async def test_udp_send_preserves_subclass_conversion_semantics(
    udp_sender: AsyncioUdpSender,
    udp_receiver: socket.socket,
    subclass_payload: tuple[BytesLike, bytes],
) -> None:
    payload, expected = subclass_payload

    await udp_sender.send(payload)
    received, _ = await asyncio.wait_for(
        asyncio.get_running_loop().sock_recvfrom(udp_receiver, 1024), timeout=1.0
    )

    assert received == expected


async def test_tcp_send_snapshots_readonly_view_of_another_mutable_exporter(
    connected_tcp: tuple[AsyncioTcpConnection, _FakeWriter],
) -> None:
    connection, writer = connected_tcp
    backing = array("B", b"payload")
    payload = memoryview(backing).toreadonly()

    await connection.send(payload)
    backing[:] = array("B", b"changed")

    assert [bytes(queued) for queued in writer.writes] == [b"payload"]


@pytest.mark.parametrize("outcome", ["success", "timeout", "cancellation"])
async def test_releasing_input_view_during_tcp_drain_preserves_queued_bytes(
    recording_event_handler, outcome: str
) -> None:
    class PausedWriter(_FakeWriter):
        def __init__(self) -> None:
            super().__init__()
            self.drain_started = asyncio.Event()
            self.release_drain = asyncio.Event()
            self.delivered: list[bytes] = []

        async def drain(self) -> None:
            self.drain_started.set()
            await self.release_drain.wait()
            self.delivered.extend(bytes(queued) for queued in self.writes)
            self.writes.clear()

    dispatcher = make_dispatcher(recording_event_handler)
    writer = PausedWriter()
    connection = AsyncioTcpConnection(
        "client:released-view",
        ConnectionRole.CLIENT,
        asyncio.StreamReader(),
        writer,
        dispatcher,
        1024,
        send_timeout_seconds=0.05 if outcome == "timeout" else None,
    )
    await dispatcher.start()
    await connection.start()
    payload = memoryview(b"queued")
    sending = asyncio.create_task(connection.send(payload))
    try:
        await asyncio.wait_for(writer.drain_started.wait(), timeout=1.0)
        payload.release()
        if outcome == "success":
            writer.release_drain.set()
            await asyncio.wait_for(sending, timeout=1.0)
        else:
            if outcome == "cancellation":
                sending.cancel()
                expected_error = asyncio.CancelledError
            else:
                expected_error = asyncio.TimeoutError
            with pytest.raises(expected_error):
                await asyncio.wait_for(sending, timeout=1.0)
            assert writer.delivered == []
            writer.release_drain.set()
            await writer.drain()

        assert writer.delivered == [b"queued"]
        assert connection.is_connected
    finally:
        writer.release_drain.set()
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        await connection.close()
        await dispatcher.stop()


async def test_releasing_input_view_during_udp_dns_preserves_datagram(
    udp_sender: AsyncioUdpSender, udp_receiver: socket.socket, monkeypatch
) -> None:
    resolution_started = asyncio.Event()
    release_resolution = asyncio.Event()

    async def resolve(*args, **kwargs):
        resolution_started.set()
        await release_resolution.wait()
        return [
            (
                socket.AF_INET,
                socket.SOCK_DGRAM,
                socket.IPPROTO_UDP,
                "",
                udp_receiver.getsockname(),
            )
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    payload = memoryview(b"payload")
    sending = asyncio.create_task(udp_sender.send(payload, host="pending.example"))
    try:
        await asyncio.wait_for(resolution_started.wait(), timeout=1.0)
        payload.release()
        release_resolution.set()
        await asyncio.wait_for(sending, timeout=1.0)
        received, _ = await asyncio.wait_for(
            asyncio.get_running_loop().sock_recvfrom(udp_receiver, 1024), timeout=1.0
        )

        assert received == b"payload"
    finally:
        release_resolution.set()
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


async def test_released_view_fails_tcp_send_without_writing_or_closing(
    connected_tcp: tuple[AsyncioTcpConnection, _FakeWriter],
) -> None:
    connection, writer = connected_tcp
    payload = memoryview(b"released")
    payload.release()

    with pytest.raises(ValueError):
        await connection.send(payload)

    assert writer.writes == []
    assert connection.is_connected
    await connection.send(b"next")
    assert writer.writes == [b"next"]


async def test_released_view_fails_udp_send_before_dns_or_socket_creation(
    udp_sender: AsyncioUdpSender, monkeypatch
) -> None:
    async def unexpected_resolution(*args, **kwargs):
        pytest.fail("Released payload reached hostname resolution")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", unexpected_resolution)
    payload = memoryview(b"released")
    payload.release()

    with pytest.raises(ValueError):
        await udp_sender.send(payload, host="unused.example")

    assert not udp_sender.is_socket_initialized
