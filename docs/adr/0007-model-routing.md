# ADR 0007 — Model routing: cheap research, strong consequences

Status: accepted (Day 6, 2026-12-31)

## Context

Day 5 split the run into planner/coder/reviewer, but every role
still ran on one model at one price. Most steps in a run are
search/read, where a cheap model is just as good; the expensive
model earns its price on patches, plans, and reviews. Routing by
prompt ("be frugal") is unenforceable and unauditable, and a
router that silently downgrades a write or a review to save money
trades correctness for cost without telling anyone.

## Decisions

1. **Route by consequence, decided by the engine.** Read-only
   proposals from the cheap tier stand. A consequential proposal
   (write/exec/`finish`/`submit_review`/unknown tool) is discarded
   unexecuted and the strong model re-asked; its action wins. The
   cheap model sees the repo; it never changes it.
2. **Review is always strong; recovery and revision start
   strong; large context is strong.** Deterministic rules
   (`decide_route`), unit-tested, printed by `foundry routing
   rules`. Same inputs, same decision.
3. **No silent downgrade, ever.** Cheap failure escalates to
   strong; strong failure ends the run `provider_error`. Cost
   pressure never moves a write or a review to the cheap tier.
4. **Integer micro-USD ledger, operator-supplied prices.** No
   shipped price table to go stale, no float drift. Unpriced
   models report unknown cost, never $0. Every call — accepted,
   discarded, failed — is recorded per role/model/tier with its
   routing reason, in the evidence and the hash-chained log.
5. **Caps are hard and honest.** Checked before each call; the
   crossing call completes and `over_cap` says so; the next call
   is refused (`cost_budget_exhausted`). A cap with unpriced
   models is refused at startup unless explicitly allowed.
6. **Savings are an estimate, labelled one.** Accepted cheap
   calls repriced at strong rates, minus discarded-proposal cost.
   The counterfactual step count is unobservable and not claimed.
7. **Escalation pays for both calls.** Tokens and cost of the
   discarded cheap proposal charge the step budget and ledger.

## Consequences

- A run's spend is attributable: which role, which model, which
  tier, and why each call went where it went.
- `--model` alone keeps pre-Day-6 semantics (both tiers the same
  model) with routing receipts; adding `--cheap-model` is the
  opt-in to actual savings.
- The planner's plan and the coder's patches are strong-authored
  even though their research is cheap — plan/patch quality is not
  where the savings come from.
