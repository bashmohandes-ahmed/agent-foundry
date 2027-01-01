# 15-Day Build Roadmap

One substantial, tested increment per day. Each day ends green: tests pass,
README/CHANGELOG updated, work committed. No day ships a mock-up.

| Day | Increment | Done when |
|---|---|---|
| 1 ✅ | Core loop, policy engine, hash-chained event log, repo indexer, token-budgeted context, providers (mock + OpenAI-compatible), verification gate, evidence bundle, CLI + demo | `foundry demo` fixes code and tests verify it; unit tests green |
| 2 ✅ | Patch engine v2: multi-file atomic patches, fuzzy anchor recovery, undo stack | Failed patch leaves workspace untouched; undo restores byte-exact |
| 3 ✅ | Test intelligence: discover test commands per stack, run only affected tests, flaky-test detection | Affected-test selection proven on a fixture repo |
| 4 ✅ | Git worktree isolation: each task in its own worktree/branch, diff review, PR-ready summary | Parallel tasks don't collide; branch diff clean |
| 5 ✅ | Multi-agent roles: planner / coder / reviewer with separate budgets and policies | Reviewer can block a bad patch in an end-to-end fixture |
| 6 ✅ | Model routing: cheap model for search/read, strong model for patch/review; cost ledger per role | Ledger shows per-role spend; routing rules unit-tested |
| 7 ✅ | Persistent memory: repo facts, past decisions, failure lessons — retrieved by relevance, capped | Second run on same repo uses stored facts, measurably fewer steps |
| 8 ✅ | Browser/tool plugins: web search + docs fetch behind policy `network` gate | Plugin actions appear in event log with policy verdicts |
| 9 | Sandbox hardening: resource limits, network-off exec profile, secret scanning of diffs | Secret in diff blocks finish; runaway process killed |
| 10 | Web UI: live event stream, diff viewer, approve/reject from browser (Arabic + English) | Full task driven from UI against demo repo |
| 11 | Benchmark harness: fixture tasks with pass/fail + steps/tokens/time; regression tracking | Benchmark table generated; Day-1 baseline recorded |
| 12 | Self-repair loop: on verify failure, structured failure analysis + bounded retries with changed strategy | Agent recovers from a seeded wrong first patch |
| 13 | IDE/protocol layer: LSP-style JSON-RPC server so editors can drive Foundry | Editor client fixture completes a task over JSON-RPC |
| 14 | Packaging: Docker image, one-line install, config file, docs site | Fresh container runs demo + a real task |
| 15 | Hardening + launch: full test pass, security review, benchmark report, release v1.0 | Tagged release with evidence-backed benchmark numbers |

## Shipped: 7 review gates + full-system builder (0.2.0)
Seven independent gates before production and blueprint-driven
A-to-Z system building with per-milestone gates. Next: model-driven
builder runs measured on the Lab rubric.

## Design principles (agent-native)

1. **Machine-readable everything** — JSON actions, JSON evidence, JSONL events.
2. **Deterministic where possible** — same inputs pack the same context.
3. **Proof over prose** — no success claim without a passing verify command.
4. **Policy outside the model** — the model proposes; the engine disposes.
5. **Budgets are hard** — steps and tokens stop the loop, not vibes.
