# ADR 0008 — Persistent memory: capped, explained, hint-only

## Context

Days 1–6 made a single run trustworthy (policy, verification gate,
evidence, roles, routing) but every run still started cold. The
roadmap's Day-7 bar: *second run on the same repo uses stored
facts, measurably fewer steps.*

## Decision

Repo-local JSON store (`.foundry/memory.json`, main repo when in a
worktree) with exactly three entry kinds — fact, decision, lesson.
Retrieval is deterministic lexical scoring with hard item/token
caps and per-hit reasons; injection is labelled a hint to verify.
The engine records outcomes (verified → fact, failure → lesson,
reviewer block → lessons); the coder may `remember` through the
write gate; every role may `recall_memory` read-only. Dedupe by
content hash reinforces; same-key entries supersede. Secrets are
refused without echo; corrupt stores are quarantined, not
overwritten; memory errors never fail a run.

## Alternatives rejected

- **Vector embeddings**: a runtime dependency and an opaque ranking
  the operator cannot audit; lexical scoring with reasons is
  deterministic, testable, and honest about why a memory surfaced.
- **Model-written free-form journal**: unbounded, unverifiable, and
  a secret-leak path. Shape-capped kinds plus engine-recorded
  outcomes keep the store small and grounded.
- **Injecting all memory**: context is a budget (Day 1). Caps keep
  memory from crowding out the task; relevance keeps it honest.
- **Trusting memory as truth**: stale facts are the classic memory
  failure. Hints + stale-file flags + the unchanged verification
  gate mean a wrong memory costs steps, never correctness.

## Consequences

Second runs on a repo start with its measured facts, decisions,
and failure lessons in context — the demo measures 6 → 3 steps on
the same reintroduced bug, both verified. The store is operator
property: readable JSON, `forget` by id, `--no-memory` opt-out.
