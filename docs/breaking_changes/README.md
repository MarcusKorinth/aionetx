# Breaking Changes Log

This directory records compatibility notes for user-visible changes that affect
supported upgrade paths between published versions.

## Entries

- [Startup waits for active shutdown](2026-12-13_start_during_shutdown.md)
  (Unreleased)
- [Background dispatcher failures remain explicit until a new run](2026-12-13_dispatcher_worker_failure.md)
  (Unreleased)
- [UDP hostname resolution and target caching](2026-12-13_udp_hostname_resolution.md)
  (Unreleased)
- [Public settings require keyword arguments](2026-12-13_keyword_only_settings.md)
  (Unreleased)
- [Datagram stop cancellation waits for active inline handlers](2026-12-13_datagram_stop_cancellation.md)
  (Unreleased)
- [TCP readiness waits require startup](2026-12-12_readiness_requires_start.md)
  (Unreleased)

## Adding an entry

Add an entry whenever a later version intentionally changes curated public
behavior or documented compatibility expectations in a way that requires user
adaptation.

Use one Markdown file per change, named:

`YYYY-MM-DD_<short_slug>.md`

Recommended structure:

1. **Summary**
2. **Before**
3. **After**
4. **Why**
5. **Migration**
6. **Scope**
