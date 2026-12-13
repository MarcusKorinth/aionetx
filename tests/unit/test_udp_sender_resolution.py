from __future__ import annotations

import asyncio
import socket

import pytest

from aionetx.api.udp import UdpInvalidTargetError, UdpSenderSettings, UdpSenderStoppedError
from aionetx.implementations.asyncio_impl.asyncio_udp_sender import AsyncioUdpSender

pytestmark = pytest.mark.behavior_critical


async def test_udp_hostname_target_roundtrip_on_default_loop():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        sender = AsyncioUdpSender(
            UdpSenderSettings(default_host="localhost", default_port=receiver.getsockname()[1])
        )
        try:
            await sender.send(b"hostname datagram")
            payload, _ = await asyncio.wait_for(
                asyncio.get_running_loop().sock_recvfrom(receiver, 1024), timeout=1.0
            )
            assert payload == b"hostname datagram"
        finally:
            await sender.stop()


async def test_hostname_resolution_reuses_one_target_and_preserves_overrides(monkeypatch):
    sender = AsyncioUdpSender(UdpSenderSettings(default_host="first.example", default_port=11000))
    resolutions = []
    sent = []

    async def resolve(host, port, **kwargs):
        resolutions.append((host, port, kwargs))
        return [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("192.0.2.1", port))]

    async def transmit(sock, payload, target):
        sent.append((payload, target))

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(sender, "_ensure_socket", lambda: None)
    monkeypatch.setattr(sender, "_send_nonblocking", transmit)
    try:
        await sender.send(b"default")
        await sender.send(b"cached")
        await sender.send(b"port only", port=12000)
        await sender.send(b"host only", host="second.example")
        await sender.send(b"default again")
        assert [(host, port) for host, port, _ in resolutions] == [
            ("first.example", 11000),
            ("first.example", 12000),
            ("second.example", 11000),
            ("first.example", 11000),
        ]
        assert all(
            options
            == {"family": socket.AF_INET, "type": socket.SOCK_DGRAM, "proto": socket.IPPROTO_UDP}
            for _, _, options in resolutions
        )
        assert [target for _, target in sent] == [
            ("192.0.2.1", 11000),
            ("192.0.2.1", 11000),
            ("192.0.2.1", 12000),
            ("192.0.2.1", 11000),
            ("192.0.2.1", 11000),
        ]
    finally:
        await sender.stop()


@pytest.mark.parametrize(
    ("host", "address"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("255.255.255.255", "255.255.255.255"),
        ("127.1", "127.0.0.1"),
        ("<broadcast>", "255.255.255.255"),
    ],
)
async def test_ipv4_literal_targets_bypass_name_resolution(host, address, monkeypatch):
    sender = AsyncioUdpSender(UdpSenderSettings(default_host=host, default_port=12345))
    sent = []

    async def unexpected_resolution(*args, **kwargs):
        pytest.fail("IPv4 literal triggered name resolution")

    async def transmit(sock, payload, target):
        sent.append(target)

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", unexpected_resolution)
    monkeypatch.setattr(sender, "_ensure_socket", lambda: None)
    monkeypatch.setattr(sender, "_send_nonblocking", transmit)
    try:
        await sender.send(b"literal")
        assert sent == [(address, 12345)]
    finally:
        await sender.stop()


@pytest.mark.parametrize("failure", ["dns", "unicode", "empty"])
async def test_unresolvable_target_raises_public_error_without_creating_socket(
    failure, monkeypatch
):
    sender = AsyncioUdpSender(UdpSenderSettings(default_host="invalid.example", default_port=12345))
    error = (
        socket.gaierror(socket.EAI_NONAME, "no address")
        if failure == "dns"
        else UnicodeError("invalid host")
    )

    async def resolve(*args, **kwargs):
        if failure != "empty":
            raise error
        return []

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    try:
        with pytest.raises(UdpInvalidTargetError, match="IPv4") as raised:
            await sender.send(b"payload")
        if failure == "empty":
            assert isinstance(raised.value.__cause__, socket.gaierror)
        else:
            assert raised.value.__cause__ is error
        assert not sender.is_socket_initialized
    finally:
        await sender.stop()


async def test_concurrent_hostname_sends_share_resolution_and_snapshot_payload(monkeypatch):
    sender = AsyncioUdpSender(UdpSenderSettings(default_host="shared.example", default_port=12345))
    started = asyncio.Event()
    release = asyncio.Event()
    second_started = asyncio.Event()
    calls = []
    sent = []

    async def resolve(*args, **kwargs):
        calls.append(args)
        started.set()
        await release.wait()
        return [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("192.0.2.2", 12345))]

    async def transmit(sock, payload, target):
        sent.append(payload)

    async def second_send():
        second_started.set()
        await sender.send(b"second")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(sender, "_ensure_socket", lambda: None)
    monkeypatch.setattr(sender, "_send_nonblocking", transmit)
    payload = bytearray(b"first")
    first = asyncio.create_task(sender.send(payload))
    second = None
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        second = asyncio.create_task(second_send())
        await asyncio.wait_for(second_started.wait(), timeout=1.0)
        payload[:] = b"changed"
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1.0)
        assert len(calls) == 1
        assert sent == [b"first", b"second"]
    finally:
        release.set()
        await asyncio.gather(*(task for task in (first, second) if task is not None))
        await sender.stop()


async def test_stop_during_hostname_resolution_does_not_create_socket(monkeypatch):
    sender = AsyncioUdpSender(UdpSenderSettings(default_host="pending.example", default_port=12345))
    started = asyncio.Event()
    release = asyncio.Event()

    async def resolve(*args, **kwargs):
        started.set()
        await release.wait()
        return [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("192.0.2.3", 12345))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    sending = asyncio.create_task(sender.send(b"pending"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await sender.stop()
        release.set()
        with pytest.raises(UdpSenderStoppedError):
            await asyncio.wait_for(sending, timeout=1.0)
        assert not sender.is_socket_initialized
    finally:
        release.set()
        await asyncio.gather(sending, return_exceptions=True)
        await sender.stop()


async def test_cancelled_hostname_resolution_leaves_socket_uninitialized(monkeypatch):
    sender = AsyncioUdpSender(UdpSenderSettings(default_host="pending.example", default_port=12345))
    started = asyncio.Event()

    async def resolve(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    sending = asyncio.create_task(sender.send(b"pending"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sending, timeout=1.0)
        assert not sender.is_socket_initialized
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)
        await sender.stop()
