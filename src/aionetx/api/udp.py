"""
Public UDP sender and receiver settings, protocols, and exceptions.

This module defines the lifecycle-light UDP sender surface together with the
managed UDP receiver protocol and their configuration dataclasses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import TracebackType
from typing import Protocol

from aionetx.api.byte_sender_protocol import ByteSenderProtocol
from aionetx.api.bytes_like import BytesLike
from aionetx.api.diagnostics import DispatcherRuntimeStats
from aionetx.api.event_delivery_settings import EventDeliverySettings
from aionetx.api.managed_transport_protocol import ManagedTransportProtocol
from aionetx.api.errors import NetworkConfigurationError, NetworkRuntimeError
from aionetx.api._validation import (
    require_bool,
    require_int_range,
    require_non_empty_str,
    require_optional_non_empty_str,
    require_positive_int,
)


class UdpSenderProtocol(ByteSenderProtocol, Protocol):
    """
    UDP sender contract built on shared byte-sender capability.

    This role is intentionally stateless/fire-and-forget at API level:
    no lifecycle state/events and no ``ManagedTransportProtocol``.
    Addressing semantics intentionally differ from connected senders:
    ``host``/``port`` can override target selection per send call.
    """

    async def send(
        self,
        data: BytesLike,
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        """
        Send raw bytes-like datagram data to a target host and port.

        Payload data is normalized to an immutable snapshot before the first
        I/O await, including hostname resolution. Non-contiguous memoryviews
        are accepted. The caller may reuse its input buffer after return
        without altering the accepted datagram.

        Targets accept IPv4 addresses, names that resolve to IPv4, and the
        ``<broadcast>`` alias. Hostname resolution is asynchronous. The sender
        caches one successfully resolved host/port pair without expiry; a
        different successfully resolved target replaces it. Recreate the sender
        to refresh an unchanged hostname. The first IPv4 result is used without
        address failover or retries.

        Args:
            data: Datagram payload to send.
            host: Optional per-call target host override.
            port: Optional per-call target port override.

        Raises:
            TypeError: If ``data`` is not bytes-like.
            UdpInvalidTargetError: If the target host/port is missing, invalid,
                or cannot be resolved to an IPv4 UDP address. Resolution errors
                retain the original exception as their cause.
            UdpSenderStoppedError: If the sender has already been stopped.
            OSError: If the underlying UDP socket reports a send failure.
        """
        raise NotImplementedError

    async def stop(self) -> None:
        """
        Close sender socket resources.

        This is resource finalization, not a managed component lifecycle
        transition. Implementations must be idempotent. After stop, send()
        must raise.
        """
        raise NotImplementedError

    async def __aenter__(self) -> UdpSenderProtocol:
        """Return ``self``; UDP sender is lazy and needs no explicit start."""
        raise NotImplementedError

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the sender's socket unconditionally."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True, kw_only=True)
class UdpSenderSettings:
    """
    Configuration for sending generic UDP datagrams.

    Target resolution precedence at send-time is:
    1) explicit ``send(..., host=..., port=...)`` arguments
    2) ``default_host`` / ``default_port`` from these settings

    Partial explicit targets are supported. For example ``send(host="x")``
    uses ``port=default_port`` and vice versa.

    Target hosts accept IPv4 addresses, IPv4-resolvable hostnames, and the
    ``<broadcast>`` alias. Enable ``enable_broadcast`` when sending broadcasts.
    Hostnames are resolved asynchronously on send. The sender caches only its
    most recent successfully resolved host/port pair, with no expiry; a new
    successful target resolution replaces it. Recreate the sender to refresh
    an unchanged hostname. No automatic address failover or retries are used.

    Attributes:
        default_host: Optional default target host. Must be non-empty and
            non-whitespace when set; defaults to ``None``. Resolution happens
            during send, not during settings validation.
        default_port: Optional default target port in ``1..65535``; defaults to
            ``None``. Missing target values must be supplied by each send call.
        local_host: Non-empty, non-whitespace local bind host for the IPv4
            socket. Defaults to ``"0.0.0.0"`` for all local interfaces.
        local_port: Local bind port in ``0..65535``. Defaults to ``0``, asking
            the operating system to select an ephemeral port.
        enable_broadcast: Boolean controlling ``SO_BROADCAST`` on the socket.
            Defaults to ``False``; enable it to send broadcast datagrams.
    """

    default_host: str | None = None
    default_port: int | None = None
    local_host: str = "0.0.0.0"
    local_port: int = 0
    enable_broadcast: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """
        Validate UDP sender configuration.

        Raises:
            InvalidNetworkConfigurationError: If bind or default target values
                are empty or outside valid UDP bounds. Missing default target
                values are allowed when every send call provides a target.
        """
        require_optional_non_empty_str(
            field_name="UdpSenderSettings.default_host", value=self.default_host
        )
        if self.default_port is not None:
            require_int_range(
                field_name="UdpSenderSettings.default_port",
                value=self.default_port,
                min_value=1,
                max_value=65535,
            )
        require_non_empty_str(field_name="UdpSenderSettings.local_host", value=self.local_host)
        require_int_range(
            field_name="UdpSenderSettings.local_port",
            value=self.local_port,
            min_value=0,
            max_value=65535,
        )
        require_bool(
            field_name="UdpSenderSettings.enable_broadcast",
            value=self.enable_broadcast,
        )


class UdpSenderStoppedError(NetworkRuntimeError):
    """Raised when send() is attempted after a UDP sender has been stopped."""


class UdpInvalidTargetError(NetworkConfigurationError):
    """Raised when a UDP send target is missing or invalid."""


class UdpReceiverProtocol(ManagedTransportProtocol, Protocol):
    """UDP datagram receiver contract built on managed lifecycle capability."""

    @property
    def dispatcher_runtime_stats(self) -> DispatcherRuntimeStats:
        """Return a point-in-time dispatcher diagnostics snapshot."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True, kw_only=True)
class UdpReceiverSettings:
    """
    Configuration for receiving generic UDP datagrams.

    ``receive_buffer_size`` limits bytes read from one datagram. An oversized
    datagram may arrive truncated without an error, depending on the platform
    and event loop. If the socket reports EMSGSIZE or Windows WSAEMSGSIZE, the
    receiver drops that datagram, emits NetworkErrorEvent, and keeps receiving.
    The discarded remainder cannot be recovered by a later receive call.

    Attributes:
        host: Non-empty, non-whitespace bind host for the IPv4 receive socket.
            Use ``"0.0.0.0"`` to bind on all local interfaces.
        port: Local receive port in ``1..65535``; required, with no default.
        receive_buffer_size: Positive integer limiting bytes read per datagram,
            not the operating system's socket receive queue. Defaults to 65535.
            Oversized-datagram handling is described above.
        enable_broadcast: Boolean controlling ``SO_BROADCAST`` on the receive
            socket; defaults to ``False``.
        event_delivery: Dispatch mode, buffering, and handler-failure policy
            for receive and lifecycle events. Defaults to a fresh
            ``EventDeliverySettings()``; its own validation rules apply.
    """

    host: str
    port: int
    receive_buffer_size: int = 65535
    enable_broadcast: bool = False
    event_delivery: EventDeliverySettings = field(default_factory=EventDeliverySettings)

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """
        Validate UDP receiver configuration.

        Raises:
            InvalidNetworkConfigurationError: If bind or receive-buffer values
                are missing or outside valid UDP bounds.
        """
        require_non_empty_str(field_name="UdpReceiverSettings.host", value=self.host)
        require_int_range(
            field_name="UdpReceiverSettings.port",
            value=self.port,
            min_value=1,
            max_value=65535,
        )
        require_positive_int(
            field_name="UdpReceiverSettings.receive_buffer_size",
            value=self.receive_buffer_size,
        )
        require_bool(
            field_name="UdpReceiverSettings.enable_broadcast",
            value=self.enable_broadcast,
        )
        self.event_delivery.validate()
