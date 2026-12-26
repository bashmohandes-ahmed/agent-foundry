# Changelog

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
