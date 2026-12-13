"""
Failure policy for supervised TCP client connection cycles.

These policies apply to exceptions in the connection/supervision cycle. They
do not retry individual sends or change their exception behavior. When
``TcpClientSettings.error_policy`` is ``None``, reconnect-enabled clients use
``RETRY`` and clients with reconnect disabled use ``FAIL_FAST``.
"""

from __future__ import annotations

from enum import Enum


class ErrorPolicy(str, Enum):
    """
    How client supervision reports a failed cycle and decides whether to retry.

    Attributes:
        RETRY: Requires reconnect to be enabled. Publish NetworkErrorEvent and
            ReconnectAttemptFailedEvent, then retry with the configured
            backoff while the client remains running.
        FAIL_FAST: Publish both failure events and end supervision for that
            failed cycle without scheduling another attempt.
        IGNORE: Suppress only the supervisor's NetworkErrorEvent for the failed
            cycle. ReconnectAttemptFailedEvent is still published. Further
            attempts require reconnect to be enabled and the client to remain
            running.

    Reconnecting after a clean disconnect is controlled by the reconnect
    setting for every policy, including FAIL_FAST.
    """

    RETRY = "retry"
    FAIL_FAST = "fail_fast"
    IGNORE = "ignore"
