# Multi-agent roles: planner / coder / reviewer

Day 5. One model doing everything grades its own work; Foundry
splits the run into three roles whose separation is enforced by
the engine, not requested in a prompt.

## The roles

| Role | May use | Policy | Default budget |
|---|---|---|---|
| planner | read-only tools | observe (forced) | 12 steps / 40k tokens |
| coder | read + write + exec | operator's mode | 40 steps / 200k tokens |
| reviewer | read-only + `submit_review` | observe (forced) | 12 steps / 60k tokens |

`foundry team roles` prints the live table. Tool allowlists are
checked in `RolePolicy` **before** the base policy: a planner
calling `write_file` or a coder calling `submit_review` is denied
with the role named, whatever mode the operator chose. Planner
and reviewer base policies are forced to observe even when the
coder runs in auto mode.

## Flow

```
task ─► planner (read-only) ─► JSON plan {steps, files, acceptance, risks}
     ─► coder (only writer, verification gate) ─► measured diff
     ─► reviewer (read-only) ─► submit_review {verdict, findings}
            approve ─► done
            block   ─► findings back to coder (bounded revisions)
            still blocked ─► blocked_by_reviewer (never "done")
```

- The plan is the coder's contract. `files` declares scope;
  changes outside it are a deterministic blocking finding.
- The reviewer judges the **measured diff** (workspace snapshot
  before vs after, so non-git and untracked files count), the
  plan, and the engine's verified flag — not the coder's summary,
  which is labelled a claim.
- A block needs at least one finding; an approve carrying a
  blocking finding is recorded as a block (`coerced: true`).
- Engine guardrails the model cannot waive: secret-like content
  in added lines (value never echoed), a deleted test file,
  out-of-scope changes, an empty diff, or an unverified coder
  result. A model approve plus a blocking guardrail is a block,
  with `source: "engine"` on the finding.
- A reviewer that submits no verdict (budget exhausted, plain
  finish) ends the run `reviewer_inconclusive`. An unreviewed
  patch is never reported as done.
- Budgets are per role and cumulative across revision rounds:
  revisions spend from the same coder/reviewer allowances, so a
  loop cannot reset its own budget. Planner failure means the
  coder never runs; coder failure means no approval is possible.

## Evidence

Every phase appends to the same hash-chained session log, each
event tagged with its role (`team_started`, `plan_accepted`,
`review_verdict`, `team_finished` plus the usual per-step
events). The result bundle carries the plan, every review round
with findings and their sources, the per-role ledger
(steps/tokens spent vs budget, policy mode), the final measured
diff, and the chain head.

## CLI

```bash
foundry team roles     # roles, tools, budgets, policies
foundry team demo      # offline: reviewer blocks a hardcoded
                       # patch that passes tests, coder revises,
                       # reviewer approves
foundry run "Fix auth" --path . --model <model> --team \
    --verify "python3 -m pytest -q" --max-revisions 2
```

`--team` composes with `--worktree`: the whole team runs inside
the task worktree and the evidence carries its identity. All
three roles use the same model today; per-role model routing
(cheap planner, strong coder/reviewer) is Day 6, and the budget
ledger here is what its cost accounting builds on.

## Limits, stated plainly

- Roles share one workspace sequentially; parallel role work
  belongs in separate worktrees (Day 4 machinery).
- The reviewer is a model judgement plus deterministic
  guardrails, not a proof: it can miss a subtle wrong patch.
  That is why the verification gate and guardrails stay
  underneath it rather than being replaced by it.
- A prose (non-JSON) plan is accepted as one step with no
  declared scope; the scope guardrail then cannot fire, and the
  plan records `structured: false` instead of pretending.
