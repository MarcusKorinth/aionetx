# TCP readiness waits require startup

## Summary

The Unreleased changes require startup before waiting for TCP readiness.

## Before

`wait_until_connected()` and `wait_until_running()` could be called before
`start()`. They kept waiting for a later startup, indefinitely without a timeout.

## After

A readiness wait on a never-started component raises `ConnectionError` before
polling. Waiting during an admitted startup still works, including its timeout.

## Why

A missing startup call should produce a usage error instead of an indefinite
wait. When a client stops after a connect failure, its readiness error also
retains the original failure as its exception cause.

## Migration

Await startup before waiting for a connection:

```python
await client.start()
connection = await client.wait_until_connected(timeout_seconds=5.0)
```

Use the same order with `server.start()` and `server.wait_until_running()`.
Creating a startup task alone does not establish that startup has begun.

## Scope

This changes TCP client and server readiness waits. UDP and multicast receivers
have no TCP readiness waiter. Validation of a non-positive polling interval
continues to raise `ValueError` before any wait begins.
