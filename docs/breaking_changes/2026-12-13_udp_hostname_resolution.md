# UDP hostname resolution and target caching

## Summary

The Unreleased UDP sender changes resolve hostnames asynchronously and cache
the most recent successfully resolved host/port pair.

## Before

Hostname handling depended on the event loop's send implementation. A send
could perform a blocking lookup or fail on an otherwise valid hostname.
The sender had no explicit hostname cache or consistent resolution error type.

## After

Hostnames resolve to IPv4 UDP addresses through the running event loop. The
sender uses the first result without address failover or retries. IPv4 numeric
addresses and the `<broadcast>` alias avoid DNS.

The cache holds one successful host/port pair without expiry. Another
successfully resolved target replaces it. DNS resolution failures raise
`UdpInvalidTargetError` with the original resolver error as their cause.

## Why

Resolution must not block the event loop or depend on whether its UDP send API
accepts hostnames. A one-entry cache avoids repeated lookups without growing
with the number of targets.

## Migration

Catch `UdpInvalidTargetError` for name-resolution failures and inspect
`__cause__` when the underlying resolver failure matters.

If an unchanged hostname must be resolved again, await the old sender's
`stop()` and create a new sender through the factory. The stopped sender cannot
be restarted. Recreating it clears the library cache; system resolver caching
still applies. Do not rely on a DNS TTL expiring the library's cached target.

## Scope

This applies to UDP sender target resolution. Per-call host/port overrides
retain their precedence over settings defaults. It does not add managed
lifecycle events to the sender or change socket send errors into retries.
