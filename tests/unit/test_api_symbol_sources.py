"""
Curated API symbol-source checks for the merge-blocking symbol gate.

Every curated ``aionetx.api`` export is checked against its intended grouping
or dedicated public module. Root exports have the same coverage except for
``__version__``, which comes from installed package metadata.
"""

from __future__ import annotations

import importlib

import aionetx
import aionetx.api as api


def test_api_symbol_root_public_api_matches_dunder_all() -> None:
    assert aionetx.PUBLIC_API == aionetx.__all__


def test_api_symbol_api_public_api_matches_dunder_all() -> None:
    assert api.PUBLIC_API == api.__all__


def test_api_symbol_root_curated_exports_come_from_grouping_modules() -> None:
    grouped_sources = {
        "AsyncioNetworkFactory": "aionetx.factories",
        "BaseNetworkEventHandler": "aionetx.api",
        "BytesReceivedEvent": "aionetx.api",
        "ComponentLifecycleState": "aionetx.api",
        "EventDeliverySettings": "aionetx.api",
        "HeartbeatConfigurationError": "aionetx.api",
        "HeartbeatProviderProtocol": "aionetx.api",
        "MulticastReceiverSettings": "aionetx.api",
        "NetworkEvent": "aionetx.api",
        "TcpHeartbeatSettings": "aionetx.api",
        "TcpReconnectSettings": "aionetx.api",
        "TcpClientSettings": "aionetx.api",
        "TcpServerSettings": "aionetx.api",
        "UdpReceiverSettings": "aionetx.api",
        "UdpSenderSettings": "aionetx.api",
    }

    assert set(grouped_sources) == set(aionetx.PUBLIC_API) - {"__version__"}
    for symbol_name, expected_module in grouped_sources.items():
        grouped_module = importlib.import_module(expected_module)
        assert getattr(aionetx, symbol_name) is getattr(grouped_module, symbol_name), symbol_name


def test_api_symbol_api_curated_exports_come_from_grouping_modules() -> None:
    grouped_sources = {
        "BaseNetworkEventHandler": "aionetx.api.events",
        "ByteSenderProtocol": "aionetx.api.protocols",
        "BytesLike": "aionetx.api.protocols",
        "BytesReceivedEvent": "aionetx.api.events",
        "ComponentLifecycleChangedEvent": "aionetx.api.events",
        "ComponentLifecycleState": "aionetx.api.lifecycle",
        "ConnectionClosedError": "aionetx.api.errors",
        "ConnectionClosedEvent": "aionetx.api.events",
        "ConnectionMetadata": "aionetx.api.lifecycle",
        "ConnectionOpenedEvent": "aionetx.api.events",
        "ConnectionRejectedEvent": "aionetx.api.events",
        "ConnectionProtocol": "aionetx.api.protocols",
        "ConnectionRole": "aionetx.api.lifecycle",
        "ConnectionState": "aionetx.api.lifecycle",
        "DispatcherRuntimeStats": "aionetx.api.diagnostics",
        "ErrorPolicy": "aionetx.api.policies",
        "EventBackpressurePolicy": "aionetx.api.policies",
        "EventDeliverySettings": "aionetx.api.policies",
        "EventDispatchMode": "aionetx.api.policies",
        "EventHandlerFailurePolicy": "aionetx.api.policies",
        "HandlerFailurePolicyStopEvent": "aionetx.api.events",
        "HeartbeatProviderProtocol": "aionetx.api.protocols",
        "HeartbeatConfigurationError": "aionetx.api.errors",
        "HeartbeatRequest": "aionetx.api.heartbeat",
        "HeartbeatResult": "aionetx.api.heartbeat",
        "TcpHeartbeatSettings": "aionetx.api.heartbeat",
        "InvalidNetworkConfigurationError": "aionetx.api.errors",
        "ManagedTransportProtocol": "aionetx.api.protocols",
        "NetworkConfigurationError": "aionetx.api.errors",
        "MulticastReceiverProtocol": "aionetx.api.protocols",
        "MulticastReceiverSettings": "aionetx.api.settings",
        "NetworkFactory": "aionetx.api.protocols",
        "NetworkErrorEvent": "aionetx.api.events",
        "NetworkEvent": "aionetx.api.events",
        "NetworkEventHandlerProtocol": "aionetx.api.protocols",
        "NetworkLayerError": "aionetx.api.errors",
        "NetworkRuntimeError": "aionetx.api.errors",
        "ReconnectAttemptFailedEvent": "aionetx.api.events",
        "ReconnectAttemptStartedEvent": "aionetx.api.events",
        "ReconnectJitter": "aionetx.api.policies",
        "ReconnectScheduledEvent": "aionetx.api.events",
        "TcpClientProtocol": "aionetx.api.protocols",
        "TcpClientSettings": "aionetx.api.settings",
        "TcpReconnectSettings": "aionetx.api.settings",
        "TcpServerProtocol": "aionetx.api.protocols",
        "TcpServerSettings": "aionetx.api.settings",
        "TypedEventRouter": "aionetx.api.typed_event_router",
        "UdpInvalidTargetError": "aionetx.api.udp",
        "UdpReceiverProtocol": "aionetx.api.protocols",
        "UdpReceiverSettings": "aionetx.api.settings",
        "UdpSenderProtocol": "aionetx.api.protocols",
        "UdpSenderSettings": "aionetx.api.settings",
        "UdpSenderStoppedError": "aionetx.api.udp",
    }

    assert set(grouped_sources) == set(api.PUBLIC_API)
    for symbol_name, expected_module in grouped_sources.items():
        grouped_module = importlib.import_module(expected_module)
        assert getattr(api, symbol_name) is getattr(grouped_module, symbol_name), symbol_name
