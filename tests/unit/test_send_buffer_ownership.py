"""Send completion leaves accepted payloads independent of caller-owned buffers."""

from __future__ import annotations

import asyncio
import socket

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
