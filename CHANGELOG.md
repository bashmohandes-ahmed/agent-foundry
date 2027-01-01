# Changelog

## 0.9.0 — Day 8: browser/tool plugins
- Plugin registry (named tool bundles, duplicate names/tools
  refused) with the built-in browser plugin: `web_search`
  (configurable HTML search endpoint, DuckDuckGo default,
  redirector-unwrapped results) and `fetch_url` (docs fetch with
  HTML→text extraction, title, outbound links).
- Network is its own policy axis — `off` / `ask` (default:
  approve each call, even in auto mode) / `allow` — separate from
  observe/approve/auto, because a fetch is read-only yet can
  exfiltrate through its query/URL. Observe-mode planner/reviewer
  may research through the gate without gaining writes; network
  shell commands follow the same gate; `--no-plugins` removes the
  tools entirely. Every proposal logs a `policy_verdict`, executed
  calls `plugin_call`, denials `plugin_denied`, plus an evidence
  ledger.
- SSRF/exfiltration hardening: http/https + ports 80/443 only, no
  URL credentials, host must resolve exclusively to public
  addresses, every redirect hop (max 3) re-validated,
  credential-named query parameters and secret-like queries
  refused without echo, response size/timeout/content-type/text
  caps, fetched text secret-redacted and labelled untrusted data
  (never instructions; verification gate unchanged). DNS
  check-then-connect TOCTOU stated plainly; address pinning is
  Day 9. All roles may research; routing treats both tools as
  cheap-tier research.
- CLI: `foundry plugins list|search|fetch|demo` (demo is an
  offline fixture proof, labelled as such), `foundry run
  --network off|ask|allow --no-plugins` composing with
  `--team`/`--worktree`/routing/memory. Docs: `docs/PLUGINS.md`,
  ADR 0009. 38 new tests (230 total).

## 0.8.0 — Day 7: persistent memory
- Repo-local memory at `.foundry/memory.json` (main repo when a
  task runs in a worktree, so it survives worktree removal):
  exactly three kinds — fact, decision, lesson — shape-capped
  (1000 chars, 12 tags, 20 files, 500 entries with deterministic
  pruning), atomic writes, corrupt store quarantined to
  `memory.json.corrupt-<ts>` and reported, never overwritten.
- Retrieval by deterministic relevance (text/tags/files, lessons
  boosted for failure tasks, reasons per hit), hard-capped at
  8 entries / ~1200 tokens injected as hints to verify — never
  proof; the verification gate is unchanged. Entries pointing at
  deleted files are flagged stale and down-ranked. Irrelevant
  entries are never injected.
- The engine records outcomes: verified finish → fact, failed
  run → lesson (with first error), reviewer block → lessons.
  Coder-only `remember` through the write gate; `recall_memory`
  read-only for all roles and cheap-tier research for routing.
  Re-storing reinforces instead of duplicating; keyed entries
  supersede predecessors (history inspectable, retrieval active
  only). Secret-like content/paths refused, value never echoed.
  Memory errors never fail a run; `--no-memory` opts out.
- CLI: `foundry memory list|add|search|forget|stats|demo`
  (offline proof: run 1 explores + remembers in 6 steps, bug
  reintroduced, run 2 retrieves and finishes verified in 3),
  `foundry run --no-memory/--memory-items/--memory-tokens`
  composing with `--team`/`--worktree`/routing. Docs:
  `docs/MEMORY.md`, ADR 0008. 30 new tests (192 total).

## 0.7.0 — Day 6: model routing + cost ledger
- Cheap model for search/read, strong model for consequences,
  enforced by the engine: a cheap proposal to write, execute,
  finish, submit a plan/review, or use an unknown tool is
  discarded unexecuted and the strong model is re-asked — its
  action is authoritative. Reviewer always strong; recovery after
  an error/denial, reviewer-revision rounds, and large context
  (>60k chars) go strong. Cheap provider failure escalates;
  strong failure ends the run `provider_error` — no silent
  downgrade of a write or a review, ever.
- Cost ledger per role/model/tier in integer micro-USD:
  every call (accepted, discarded, failed) recorded with its
  routing reason in the evidence bundle, the team ledger, and
  the hash-chained log (`model_call` events). Prices are
  operator-supplied per 1M tokens; unpriced models report
  unknown cost, never $0. Estimated net savings vs all-strong
  (accepted cheap calls repriced, minus discarded-proposal
  cost), labelled an estimate. Escalated steps pay both calls'
  tokens and cost.
- Hard cost caps (`--max-cost-usd`, per-role in the library):
  checked before each call, crossing call completes with
  `over_cap` flagged, next call refused as
  `cost_budget_exhausted`. Cap + unpriced models refused at
  startup unless `--allow-unpriced`.
- CLI: `foundry routing rules|explain|demo` (offline proof:
  3 cheap proposals discarded, ledger priced per role),
  `foundry run --cheap-model/--strong-model` with per-tier
  price flags, composing with `--team`/`--worktree`; `--model`
  alone keeps single-model semantics with routing receipts.
  Docs: `docs/MODEL_ROUTING.md`, ADR 0007. 32 new tests
  (162 total).

## 0.6.0 — Day 5: multi-agent roles
- Planner / coder / reviewer with engine-enforced separation:
  tool allowlists checked before the base policy, planner and
  reviewer forced to observe mode (read-only) whatever the
  operator mode, only the coder writes/executes, only the
  reviewer may `submit_review`. Per-role step/token budgets,
  cumulative across revision rounds, with a per-role ledger in
  the evidence.
- Planner must finish with a validated JSON plan (steps, file
  scope, acceptance, risks); prose plans recorded unstructured
  with no scope. Reviewer judges the measured snapshot diff
  (non-git and untracked files included), not the coder's
  summary; blocking verdicts return findings to the coder for
  bounded revisions (`--max-revisions`), exhausted revisions end
  `blocked_by_reviewer` even with green tests, and no verdict
  ends `reviewer_inconclusive` — an unreviewed patch is never
  done.
- Deterministic guardrails override a model approve: secret-like
  content in added lines (value never echoed), deleted test
  file, out-of-scope change, empty diff, unverified coder
  result. Approve-with-blocking-finding coerces to block.
- CLI: `foundry team roles|demo` (offline proof: hardcoded patch
  blocked, revised, approved), `foundry run --team` composing
  with `--worktree`; per-role system prompts; one hash-chained
  log with role-tagged events. Also fixed a Day-4 regression
  that crashed `foundry gates` with a NameError.
  Docs: `docs/MULTI_AGENT.md`, ADR 0006. 25 new tests (130 total).

## 0.5.0 — Day 4: git worktree isolation
- One task, one worktree, one branch: `foundry worktree
  create|list|diff|summary|commit|remove|prune` and
  `foundry run --worktree --base <ref>`. Each task gets a linked
  worktree on `foundry/<slug>` pinned to a base commit; the main
  checkout is never touched, parallel tasks editing the same file
  cannot collide, and concurrent creators are serialised by a lock
  in the git common dir (distinct ids/branches/paths, proven by a
  threaded test). A dirty main checkout is reported in the creation
  result and never carried into the task.
- Diff review against the pinned base covers committed, staged,
  unstaged and untracked changes with per-file stats (`.foundry/`
  excluded, truncation flagged). PR-ready summary: title, changes,
  commits, totals, `git merge-tree` merge check with conflicted
  files named; verification stated only when the operator supplies
  it — never invented.
- Safe lifecycle: commit refuses secret-like paths and never stages
  `.foundry/`; remove refuses dirty worktrees and unmerged-branch
  deletion unless forced; a vanished directory reports `missing`.
  Agent evidence carries the worktree identity; read-only
  `worktree_status` tool works in every policy mode.
  Docs: `docs/WORKTREES.md`, ADR 0005. 24 new tests (105 total).

## 0.4.0 — Day 3: test intelligence
- Discovery: test commands per stack from repo evidence (Node
  scripts/package-manager/jest-vitest-mocha, Python pytest-vs-unittest,
  Go, Rust, Maven/Gradle, .NET, Ruby, PHP, Makefile fallback), each
  reported with its evidence; placeholder npm scripts rejected.
- Affected-test selection: reverse-dependency closure over a parsed
  import graph (Python AST incl. relative/src-layout, JS/TS relative
  imports, Go package rule) plus naming conventions, every selected
  test with reasons. Config changes, deleted modules and uncovered
  changed code escalate to the full suite instead of silently
  skipping; runners that cannot target a subset say so.
- Flaky detection: repeated runs classify stable_pass / stable_fail /
  flaky with per-test outcomes parsed from unittest/pytest/Go/Jest;
  a fail-then-pass never counts as verified (CLI exit 3). History in
  `.foundry/test-history.json` (capped 200); `foundry tests
  discover|affected|run|flaky`.
- Agent tools `discover_tests` / `affected_tests` (read-only) and
  `run_tests` (exec-gated, repeats 1–10); evidence bundle carries the
  last report. `run_tests` never satisfies the verification gate.
  Docs: `docs/TEST_INTELLIGENCE.md`, ADR 0004. 32 new tests (81 total).

## 0.3.0 — Day 2: patch engine v2
- Atomic multi-file patch transactions (`apply_patch`: patch/create/
  delete/write ops): all operations validate in memory first, commit
  via temp-file + fsync + rename, mid-commit failure rolls back.
  A failed patch leaves the workspace untouched.
- Fuzzy anchor recovery: exact unique anchor first, then unique
  whitespace-normalised match (re-indented), then unique similarity
  match (≥0.85 / ≥0.92 single-line, ≥0.05 margin). Ambiguity fails
  loudly with scores; the engine never guesses a location.
- Byte-exact undo/redo journal (`.foundry/undo.json`, 50 transactions
  / 10 MB cap): CRLF, no-trailing-newline, created and deleted files
  round-trip exactly; undo refuses to clobber later edits unless
  forced; new patch clears redo. `write_file`/`patch_file` are
  transactions too. CLI: `foundry undo|redo|patch-history`.
- Policy checks every `apply_patch` path; undo/redo are writes for
  the verification gate. Docs: `docs/PATCH_ENGINE.md`, ADR 0003.
  22 new tests (49 total).

## 0.2.0 — Seven gates + full-system builder
- `foundry gates`: 7 independent review gates before production
  (requirements, architecture, correctness, tests, security,
  reliability, release), evidence in the hash-chained log, failing
  gate blocks production and routes back with bounded retries.
- `foundry build`: full-system builder capability — blueprint
  decomposition into milestones/component tasks with Lab roles,
  per-milestone gates, final production verdict. Flagship example
  workload: app-marketplace-class platform blueprint; offline demo
  scaffolds a minimal skeleton and proves the pipeline (5 milestones,
  7/7 gates). Docs: `docs/GATES_AND_BUILDER.md`.

## Unreleased — Software Engineer Lab
- `foundry lab list|run`: planner/coder/reviewer/tester/scorer pipeline
  with separation of duties and a fixed 100-point rubric.
- Three seeded experiments (bug fix, feature-from-spec, hardening) that
  run offline; `--model` measures a real model on the same rubric,
  `--spec` runs custom experiments. Reports: JSON + Markdown per run.
- Reviewer catches test-weakening and secret-like content; Tester
  re-verifies outside the agent. Docs: `docs/LAB.md`, ADR 0002.

## 0.1.0 — Day 1
- Core agent loop with step/token budgets and verification gate.
- Policy engine: observe/approve/auto, command allowlist, secret-path denial.
- Hash-chained append-only session event log with replay + tamper detection.
- Repo indexer (symbols/imports) and task-relevance file ranking.
- Deterministic token-budgeted context packing.
- Providers: deterministic mock + OpenAI-compatible (incl. Ollama shim).
- CLI: `demo`, `index`, `run`, `replay`. Zero runtime dependencies.
