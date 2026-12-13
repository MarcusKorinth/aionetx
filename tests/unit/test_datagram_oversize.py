from __future__ import annotations

import asyncio
import errno
import socket
import sys

import pytest

from aionetx.api.bytes_received_event import BytesReceivedEvent
from aionetx.api.component_lifecycle_state import ComponentLifecycleState
from aionetx.api.connection_lifecycle import ConnectionRole
from aionetx.api.connection_metadata import ConnectionMetadata
from aionetx.api.event_delivery_settings import EventDeliverySettings, EventDispatchMode
from aionetx.api.multicast_receiver_settings import MulticastReceiverSettings
from aionetx.api.network_error_event import NetworkErrorEvent
from aionetx.api.udp import UdpReceiverSettings
from aionetx.implementations.asyncio_impl.asyncio_multicast_receiver import (
    AsyncioMulticastReceiver,
)
from aionetx.implementations.asyncio_impl.asyncio_udp_receiver import AsyncioUdpReceiver

pytestmark = pytest.mark.behavior_critical


class _ScriptedSocket:
    def __init__(self, error: OSError) -> None:
        self.error = error
        self.calls = 0
        self.closed = False

    def recvfrom(self, size):
        self.calls += 1
        if self.calls == 1:
            raise self.error
        if self.calls == 2:
            return b"ok", ("127.0.0.1", 4242)
        raise BlockingIOError

    def setsockopt(self, *args):
        pass

    def close(self):
        self.closed = True


class _ScriptedLoop:
    async def sock_recvfrom(self, sock, size):
        if sock.calls >= 2:
            await asyncio.Future()
        return sock.recvfrom(size)


async def _start_with_socket(receiver, sock, port=12345):
    assert await receiver._begin_startup()
    role = (
        ConnectionRole.MULTICAST_RECEIVER
        if isinstance(receiver, AsyncioMulticastReceiver)
        else ConnectionRole.UDP_RECEIVER
    )
    await receiver._complete_startup(
        sock=sock,
        metadata=ConnectionMetadata(
            connection_id=receiver._connection_id,
            role=role,
            local_host="127.0.0.1",
            local_port=port,
        ),
        receive_buffer_size=4,
    )


@pytest.mark.parametrize(
    ("role", "mode", "error_code", "fallback"),
    [
        ("udp", EventDispatchMode.INLINE, "emsgsize", False),
        ("udp", EventDispatchMode.BACKGROUND, "wsa_errno", False),
        ("multicast", EventDispatchMode.INLINE, "wsa_winerror", True),
        ("multicast", EventDispatchMode.BACKGROUND, "emsgsize", True),
    ],
)
async def test_oversized_datagram_keeps_socketless_receiver_running(
    role, mode, error_code, fallback, awaitable_recording_event_handler, monkeypatch
):
    if error_code == "wsa_winerror":
        error = OSError("oversized datagram")
        error.winerror = 10040
    else:
        error = OSError(errno.EMSGSIZE if error_code == "emsgsize" else 10040, "oversized datagram")
    sock = _ScriptedSocket(error)
    delivery = EventDeliverySettings(dispatch_mode=mode)
    handler = awaitable_recording_event_handler
    receiver = (
        AsyncioUdpReceiver(
            UdpReceiverSettings(host="127.0.0.1", port=12345, event_delivery=delivery), handler
        )
        if role == "udp"
        else AsyncioMulticastReceiver(
            MulticastReceiverSettings(group_ip="239.255.0.1", port=12345, event_delivery=delivery),
            handler,
        )
    )
    recv = receiver._recv_nonblocking
    scripted_loop = object() if fallback else _ScriptedLoop()

    async def receive(loop, active_socket, size):
        return await recv(scripted_loop, active_socket, size)

    monkeypatch.setattr(receiver, "_recv_nonblocking", receive)
    await _start_with_socket(receiver, sock)
    try:
        await asyncio.wait_for(handler.bytes_received.wait(), timeout=1.0)
        assert receiver.lifecycle_state == ComponentLifecycleState.RUNNING
        assert not receiver._task.done()
        assert not sock.closed
        assert len(handler.error_events) == 1
        assert handler.error_events[0].error is error
        assert handler.error_events[0].resource_id == receiver._connection_id
        assert [event.data for event in handler.received_events] == [b"ok"]
        assert handler.received_events[0].remote_port == 4242
        assert handler.closed_events == []
    finally:
        await receiver.stop()
    assert sock.closed


async def test_other_receive_oserror_still_stops_receiver(
    awaitable_recording_event_handler, monkeypatch
):
    error = OSError(errno.EBADF, "invalid socket")
    sock = _ScriptedSocket(error)
    handler = awaitable_recording_event_handler
    receiver = AsyncioUdpReceiver(UdpReceiverSettings(host="127.0.0.1", port=12345), handler)

    async def receive(*args):
        raise error

    monkeypatch.setattr(receiver, "_recv_nonblocking", receive)
    await _start_with_socket(receiver, sock)
    receive_task = receiver._task
    await asyncio.wait_for(receive_task, timeout=1.0)
    assert receiver.lifecycle_state == ComponentLifecycleState.STOPPED
    assert sock.closed
    assert handler.error_events[0].error is error
    assert handler.received_events == []


@pytest.mark.parametrize("loop_kind", ["default", "windows_selector"])
def test_oversized_datagram_loopback_keeps_receiving(loop_kind):
    if loop_kind == "windows_selector" and sys.platform != "win32":
        pytest.skip("Windows selector behavior requires Windows")

    async def scenario():
        first_received = asyncio.Event()
        valid_received = asyncio.Event()
        received = []
        errors = []

        class Handler:
            async def on_event(self, event):
                if isinstance(event, NetworkErrorEvent):
                    errors.append(event.error)
                    first_received.set()
                elif isinstance(event, BytesReceivedEvent):
                    received.append(event.data)
                    (valid_received if event.data == b"ok" else first_received).set()

        with (
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver_socket,
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
        ):
            receiver_socket.bind(("127.0.0.1", 0))
            receiver_socket.setblocking(False)
            address = receiver_socket.getsockname()
            receiver = AsyncioUdpReceiver(
                UdpReceiverSettings(host="127.0.0.1", port=address[1], receive_buffer_size=4),
                Handler(),
            )
            await _start_with_socket(receiver, receiver_socket, address[1])
            try:
                sender.sendto(b"x" * 64, address)
                await asyncio.wait_for(first_received.wait(), timeout=1.0)
                assert receiver.lifecycle_state == ComponentLifecycleState.RUNNING
                if errors:
                    assert len(errors) == 1
                    assert errors[0].errno in (errno.EMSGSIZE, 10040)
                    assert received == []
                else:
                    assert received == [b"xxxx"]
                sender.sendto(b"ok", address)
                await asyncio.wait_for(valid_received.wait(), timeout=1.0)
                assert received[-1] == b"ok"
                assert receiver.lifecycle_state == ComponentLifecycleState.RUNNING
            finally:
                await receiver.stop()

    loop_factory = asyncio.SelectorEventLoop if loop_kind == "windows_selector" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(scenario())
