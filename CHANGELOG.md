# Changelog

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
