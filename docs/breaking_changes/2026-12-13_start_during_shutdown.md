# Startup waits for active shutdown

## Summary

The Unreleased startup changes coordinate a new managed transport run with
shutdown from the previous run.

## Before

Startup could race terminal callbacks or dispatcher cleanup after the lifecycle
state had already reached `STOPPED`. A restart requested from an active shutdown
handler could wait on the handler's own completion.

## After

An external `start()` waits for shared shutdown and retained cleanup tasks
before attempting startup. TCP clients also wait for an old supervisor's
natural shutdown to finish. A joined shutdown failure propagates to the
waiting starter instead of opening a new run.

Cancelling the waiting starter remains local: shared shutdown continues. A
`start()` from the same active shutdown handler, its awaited child, or the
owning shutdown task raises `NetworkRuntimeError` instead of joining itself.

## Why

The next run must not reuse resources or a dispatcher that the previous run is
still cleaning up. Rejecting a self-dependent restart avoids a deadlock.

## Migration

Move restart orchestration outside the handler. Let the handler return and
signal an application coordinator to restart the component. Do not await
`start()` from the active shutdown handler or from a child that it awaits.

An external coordinator can await `stop()`, handle its outcome, then await
`start()`. An external startup already arriving during shutdown joins that
shutdown automatically. Handle a joined cleanup error before deciding whether
another startup is safe; `STOPPED` alone does not prove old cleanup tasks ended.

## Scope

This applies to managed TCP clients, TCP servers, UDP receivers, and multicast
receivers. TCP client startup still begins supervision without waiting for a
peer connection. Lifecycle-light UDP senders are outside this contract.
