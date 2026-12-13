# Datagram stop cancellation waits for active inline handlers

## Summary

The Unreleased changes align cancelled UDP and multicast shutdown owners with
TCP shutdown owners when an INLINE event handler is active.

## Before

Cancelling the owning receiver `stop()` call could return `CancelledError`
while the active handler and deferred terminal cleanup were still running.

## After

The owning call waits for that handler and shared terminal cleanup before
raising `CancelledError`. Repeated cancellation leaves cleanup running.
Other stop callers can still observe successful completion.

## Why

The owner should return only after cleanup reaches a safe completion point.
All managed transports now follow the same cancellation rule.

## Migration

Ensure INLINE handlers finish without waiting for the external stop owner to
return. Release any application gate blocking the handler before awaiting the
cancelled stop task. A timeout that cancels the stop owner may take longer than
its deadline while the handler remains active.

## Scope

This changes UDP and multicast receiver stop owners during active INLINE
handlers. Cancellation of a caller joining an existing owner's still-pending
waiter remains local and does not cancel shared cleanup.
