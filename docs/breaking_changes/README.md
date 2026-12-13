# Breaking Changes Log

- [Dispatcher worker failure](2026-12-13_dispatcher_worker_failure.md)
- [UDP hostname resolution](2026-12-13_udp_hostname_resolution.md)
- [Readiness requires startup](2026-12-12_readiness_requires_start.md)
- [Start during shutdown](2026-12-13_start_during_shutdown.md)
- [Datagram stop cancellation](2026-12-13_datagram_stop_cancellation.md)

This directory records compatibility notes for user-visible changes that affect
supported upgrade paths between published versions.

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
