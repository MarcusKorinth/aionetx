# Public settings require keyword arguments

## Summary

The Unreleased changes make all eight public settings dataclasses keyword-only.
Defaults and validation of keyword values remain unchanged.

## Before

Settings accepted positional arguments in field declaration order:

```python
settings = TcpClientSettings("127.0.0.1", 9000)
```

## After

Positional constructor arguments raise `TypeError` before validation. Constructor
signatures expose keyword-only parameters. Dataclass positional class patterns
are no longer available for these settings.

## Why

Named arguments keep configuration explicit and prevent newly inserted fields
from silently changing what a positional argument means. The documented examples
already use named settings fields.

## Migration

Pass each field by name:

```python
settings = TcpClientSettings(host="127.0.0.1", port=9000)
```

Use named fields in class patterns, such as
`case TcpClientSettings(host=host, port=port):`, instead of positional patterns.
Dataclass equality, representation, and `dataclasses.replace()` keep their
existing behavior. Field renames, removals, and default changes still need
separate compatibility review.

## Scope

This applies to `TcpClientSettings`, `TcpServerSettings`, `UdpSenderSettings`,
`UdpReceiverSettings`, `MulticastReceiverSettings`, `TcpReconnectSettings`,
`TcpHeartbeatSettings`, and `EventDeliverySettings`.

Heartbeat request/result models, events, metadata, diagnostics, and internal
state dataclasses are unchanged.
