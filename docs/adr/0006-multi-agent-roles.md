# ADR 0006 — Multi-agent roles: separation enforced by the engine

Status: accepted (Day 5, 2026-12-30)

## Context

Days 1–4 made a single run trustworthy (verification gate, atomic
patches, test intelligence, worktree isolation), but one model
still planned, wrote, and effectively graded its own work: the
only check after the coder was a test command. The Lab (0.2.0)
showed planner/reviewer separation inside scored experiments;
Day 5 makes it the real run path.

## Decisions

1. **Roles are tool allowlists, not personas.** `RolePolicy`
   checks the role's tool set before the base policy. Planner and
   reviewer get read-only tools plus (reviewer only)
   `submit_review`; the coder alone gets write/exec. A role
   cannot prompt its way into another role's tools.
2. **Planner/reviewer policy is forced observe.** The operator's
   mode governs the coder only. Running `--mode auto` must not
   quietly give the reviewer write access.
3. **The plan is a contract with declared scope.** JSON
   `{steps, files, acceptance, risks}`, validated field by field;
   out-of-scope changes are an engine blocking finding. Prose
   plans are accepted but recorded `structured: false` with no
   scope, never silently upgraded.
4. **Reviewer judges the measured diff, not the claim.**
   Snapshot-vs-snapshot diff (works without git, covers
   untracked files) plus the engine's verified flag; the coder's
   summary is labelled a claim in the review task.
5. **Verdicts are structured and engine-checked.** Block needs
   findings; approve-with-blocking-finding coerces to block;
   deterministic guardrails (secret-like added content, deleted
   test file, out-of-scope, empty diff, unverified) override a
   model approve, with the finding source named. No verdict
   means `reviewer_inconclusive`, never done. Exhausted
   revisions mean `blocked_by_reviewer`, even with green tests.
6. **Budgets are per role and cumulative across rounds.**
   Revisions cannot reset the coder/reviewer allowance; planner
   failure stops the run before any write.
7. **One hash-chained log for the team.** Every event carries
   its role; the evidence bundle carries plan, review rounds,
   per-role ledger, and final diff.
8. **No new dependencies.** Standard library only, like every
   previous day.

## Consequences

- Day 6 model routing plugs into the role specs and ledger:
  cheap model for planner, strong for coder/reviewer, cost per
  role already measured.
- Review quality is still model judgement; guardrails and the
  verification gate remain the floor under it.
- Sequential phases in one workspace; parallel teams use Day 4
  worktrees, one team per branch.
