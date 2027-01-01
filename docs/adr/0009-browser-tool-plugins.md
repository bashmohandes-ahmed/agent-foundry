# ADR 0009 — Browser/tool plugins: network as its own policy axis

## Context

Days 1–7 made a run trustworthy and repo-aware, but the agent could
not read anything outside the workspace — no upstream docs, no
error-message lookup. The roadmap's Day-8 bar: *web search + docs
fetch behind policy `network` gate; plugin actions appear in the
event log with policy verdicts.*

## Decision

A `PluginRegistry` of named tool bundles; the built-in browser
plugin provides `web_search` and `fetch_url`. Network becomes a
separate policy axis (`off`/`ask`/`allow`, default `ask` — approval
per call even in auto mode) because a fetch is read-only yet can
exfiltrate through its query/URL; observe mode may research through
the gate without gaining writes. The handler re-validates
everything the model chose: scheme/port/credentials, DNS resolving
exclusively to public addresses (SSRF), every redirect hop,
credential-named query parameters, size/timeout/content-type caps.
Results are secret-redacted and labelled untrusted data; verdicts,
executed calls and denials are hash-chained events plus an evidence
ledger. Transport/resolver are injectable for offline tests/demo.

## Alternatives rejected

- **Treating fetch as a plain read tool**: exfiltration via URL is
  exactly the risk read tools don't have; it needs its own gate.
- **Shelling out to curl**: bypasses structured validation, logging
  and caps; network shell commands now follow the same gate.
- **A headless browser**: a heavy dependency for docs text;
  extraction over stdlib `html.parser` covers the research need.
  Interactive browsing is a different product surface.
- **Trusting fetched content**: prompt injection via docs pages is
  the classic failure. Untrusted labelling + the unchanged
  verification gate mean a hostile page can waste steps, never
  finish a task or approve a patch.

## Consequences

The agent can research upstream docs under operator control, with
every call approved, logged and receipted. Known limit: DNS
check-then-connect leaves a rebinding (TOCTOU) window; pinning the
validated address is Day 9 sandbox work.
