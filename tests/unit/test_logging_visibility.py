from __future__ import annotations
import asyncio
import json
import logging
from pathlib import Path
import re
import socket
import subprocess
import sys
import textwrap

import pytest

from aionetx.api.tcp_reconnect_settings import TcpReconnectSettings
from aionetx.api.tcp_client import TcpClientSettings
from aionetx.api.tcp_server import TcpServerSettings
from aionetx.implementations.asyncio_impl.asyncio_tcp_client import AsyncioTcpClient
from aionetx.implementations.asyncio_impl.asyncio_tcp_server import AsyncioTcpServer


class NoopHandler:
    async def on_event(self, event) -> None:  # pragma: no cover - behavior is logger-focused
        return None


def _unused_port(socket_type: socket.SocketKind = socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, socket_type) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_client_and_server_emit_lifecycle_debug_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    handler = NoopHandler()
    port = _unused_port()

    server = AsyncioTcpServer(
        TcpServerSettings(host="127.0.0.1", port=port, max_connections=64), handler
    )
    await server.start()

    client = AsyncioTcpClient(
        TcpClientSettings(
            host="127.0.0.1", port=port, reconnect=TcpReconnectSettings(enabled=False)
        ),
        handler,
    )
    await client.start()
    await client.wait_until_connected(timeout_seconds=1.0)
    await client.stop()
    await server.stop()

    messages = [record.getMessage() for record in caplog.records]
    assert any("Starting TCP client" in message for message in messages)
    assert any("TCP client stopped" in message for message in messages)
    assert any("Starting TCP server" in message for message in messages)
    assert any("TCP server stopped" in message for message in messages)


async def _exercise_logger_hierarchy() -> None:
    from aionetx import (
        AsyncioNetworkFactory,
        BytesReceivedEvent,
        MulticastReceiverSettings,
        UdpReceiverSettings,
        UdpSenderSettings,
    )

    class ReceiveBytes:
        def __init__(self) -> None:
            self.received: asyncio.Queue[bytes] = asyncio.Queue()

        async def on_event(self, event) -> None:
            if isinstance(event, BytesReceivedEvent):
                self.received.put_nowait(event.data)

        async def read_exactly(self, size: int) -> bytes:
            data = bytearray()
            while len(data) < size:
                data.extend(await asyncio.wait_for(self.received.get(), 2.0))
            return bytes(data)

    factory = AsyncioNetworkFactory()
    server_handler, client_handler, udp_handler = ReceiveBytes(), ReceiveBytes(), ReceiveBytes()
    tcp_port, udp_port = _unused_port(), _unused_port(socket.SOCK_DGRAM)
    server = factory.create_tcp_server(
        TcpServerSettings(host="127.0.0.1", port=tcp_port, max_connections=4), server_handler
    )
    client = factory.create_tcp_client(
        TcpClientSettings(
            host="127.0.0.1", port=tcp_port, reconnect=TcpReconnectSettings(enabled=False)
        ),
        client_handler,
    )
    receiver = factory.create_udp_receiver(
        UdpReceiverSettings(host="127.0.0.1", port=udp_port), udp_handler
    )
    sender = factory.create_udp_sender(
        UdpSenderSettings(default_host="127.0.0.1", default_port=udp_port)
    )
    multicast = factory.create_multicast_receiver(
        MulticastReceiverSettings(group_ip="239.1.2.3", port=udp_port), NoopHandler()
    )
    try:
        await server.start()
        await receiver.start()
        await client.start()
        await client.wait_until_connected(timeout_seconds=2.0)
        assert client.connection is not None
        await client.connection.send(b"request")
        assert await server_handler.read_exactly(len(b"request")) == b"request"
        await server.connections[0].send(b"response")
        assert await client_handler.read_exactly(len(b"response")) == b"response"
        await sender.send(b"datagram")
        assert await asyncio.wait_for(udp_handler.received.get(), 2.0) == b"datagram"
    finally:
        await asyncio.gather(
            client.stop(), server.stop(), receiver.stop(), sender.stop(), multicast.stop()
        )


def test_documented_logger_names_match_transport_round_trip() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    documentation = (repo_root / "docs" / "logging.md").read_text(encoding="utf-8")
    hierarchy = documentation.split("## Logger hierarchy\n", 1)[1].split("\n## ", 1)[0]
    prefix_match = re.search(r"prefix `([^`]+)`", hierarchy)
    assert prefix_match is not None
    documented_names = {
        prefix_match[1] + name
        for name in re.findall(r"^\| `([^`]+)`\s*\|", hierarchy, flags=re.MULTILINE)
    }
    # Intercept production logger requests before importing the package in a
    # fresh interpreter; the parent process's imports and logger registry cannot
    # supply names or hide a missing runtime logger.
    script = textwrap.dedent(
        """
        import asyncio
        import json
        import logging
        from pathlib import Path
        import sys

        sys.path.insert(0, str(Path.cwd() / "src"))

        created_names = set()
        original_get_logger = logging.getLogger

        def track_logger(*args, **kwargs):
            logger = original_get_logger(*args, **kwargs)
            if logger.name.startswith("aionetx."):
                created_names.add(logger.name)
            return logger

        logging.getLogger = track_logger
        from tests.unit.test_logging_visibility import _exercise_logger_hierarchy

        asyncio.run(_exercise_logger_hierarchy())
        print(json.dumps(sorted(created_names)))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert set(json.loads(result.stdout)) == documented_names
