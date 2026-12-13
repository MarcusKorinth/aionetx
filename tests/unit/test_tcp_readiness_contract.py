"""Readiness waits report usage and connect failures without losing their cause."""

from __future__ import annotations

import pytest

from aionetx.api.error_policy import ErrorPolicy
from aionetx.api.tcp_client import TcpClientSettings
from aionetx.api.tcp_reconnect_settings import TcpReconnectSettings
from aionetx.api.tcp_server import TcpServerSettings
from aionetx.implementations.asyncio_impl.asyncio_tcp_client import AsyncioTcpClient
from aionetx.implementations.asyncio_impl.asyncio_tcp_server import AsyncioTcpServer

pytestmark = pytest.mark.behavior_critical


def _component(role, handler):
    if role == "client":
        client = AsyncioTcpClient(TcpClientSettings(host="127.0.0.1", port=12345), handler)
        return client, client.wait_until_connected
    server = AsyncioTcpServer(
        TcpServerSettings(host="127.0.0.1", port=12345, max_connections=4), handler
    )
    return server, server.wait_until_running


@pytest.mark.parametrize("role", ["client", "server"])
@pytest.mark.parametrize("timeout", [None, 1.0])
async def test_readiness_wait_before_start_fails_without_polling(
    role, timeout, recording_event_handler, monkeypatch
):
    component, wait = _component(role, recording_event_handler)

    async def unexpected_wait():
        pytest.fail("a never-started component must fail before polling")

    monkeypatch.setattr(component._status_changed, "wait", unexpected_wait)
    with pytest.raises(ConnectionError, match="not been started"):
        await wait(timeout_seconds=timeout)
    assert recording_event_handler.events == []


@pytest.mark.parametrize("role", ["client", "server"])
@pytest.mark.parametrize("interval", [0, -0.5])
async def test_readiness_wait_rejects_nonpositive_poll_interval(
    role, interval, recording_event_handler
):
    _, wait = _component(role, recording_event_handler)
    with pytest.raises(ValueError):
        await wait(poll_interval_seconds=interval)


@pytest.mark.parametrize("reconnect_enabled", [False, True])
async def test_stopped_client_readiness_wait_preserves_connect_error(
    reconnect_enabled, recording_event_handler
):
    error = ConnectionRefusedError("connection refused")

    async def refuse_connection(**kwargs):
        raise error

    client = AsyncioTcpClient(
        TcpClientSettings(
            host="127.0.0.1",
            port=12345,
            error_policy=ErrorPolicy.FAIL_FAST,
            reconnect=TcpReconnectSettings(enabled=reconnect_enabled),
        ),
        recording_event_handler,
        connection_opener=refuse_connection,
    )
    await client.start()
    try:
        supervisor = client._supervisor_task
        assert supervisor is not None
        await supervisor
        with pytest.raises(ConnectionError, match="stopped") as raised:
            await client.wait_until_connected()
        assert raised.value.__cause__ is error
    finally:
        await client.stop()
