# Model routing + cost ledger

Day 6. Most agent steps are search/read, where a cheap model is
just as good; patching and reviewing are where quality decides the
outcome. Foundry routes by consequence, enforced by the engine —
not by asking the model to be frugal.

## The rules

`foundry routing rules` prints them; `foundry routing explain
--role coder --tool patch_file` shows the decision for a situation.

| Reason | Rule |
|---|---|
| `review_always_strong` | The reviewer role never touches the cheap model. Judging a diff is the highest-leverage call in a run. |
| `recovery_after_failure` | Last observation was an error or policy denial → next call strong. Cheap models loop on failures; strong models change strategy. |
| `revision_round` | A coder sent back by the reviewer opens the round strong. |
| `large_context` | Task + history over 60,000 chars → strong for the rest of the run. |
| `research` | Otherwise cheap. Read-only proposals (`read_file`, `search`, `index`, `git_diff`, test discovery, …) are accepted as-is. |
| `escalated_proposal:<tool>` | The cheap model proposed a consequential tool — any write, any exec, `finish`, `submit_review`, or an unknown tool. The proposal is **discarded, never executed**, and the strong model is re-asked (it sees the proposed tool name, not the cheap model's arguments). Its action is authoritative. |
| `cheap_provider_error` | The cheap call raised → the strong model is asked instead. Never the reverse: if the strong model fails, the run ends `provider_error`. There is no silent downgrade of a write or a review. |

Consequences worth knowing:

- A cheap model can never land a patch, run a command, finish a
  task, submit a plan, or approve a review — however confident it
  sounds. The planner researches cheaply but its plan is authored
  by the strong model; the coder explores cheaply but every write
  is a strong decision.
- An escalated step pays for **both** calls in tokens and cost.
  Routing is not a way to hide spend from the budgets.
- Routing composes with Day 5 roles: each role gets its own
  routed provider (own system prompt) sharing one cost ledger, so
  spend is attributable per role across revision rounds.

## The cost ledger

Every call — accepted, discarded, or failed — is recorded with
role, model, tier, routing reason, input/output tokens, and cost
in **integer micro-USD** (no float drift; costs round up to the
next micro, never to free). The ledger appears in:

- the evidence bundle (`cost_ledger`: totals, `by_role`,
  `by_model`, `by_tier`, and every entry),
- the team ledger (per-role `model_calls`, `discarded_calls`,
  `known_cost_usd` next to steps/tokens),
- the hash-chained event log (`model_call` events; routing
  decisions also ride on `action_proposed`).

Prices are **operator-supplied** (USD per 1M tokens). Foundry
ships no price table to go stale. A model without prices is
*unpriced*: its calls are counted, its cost reported as unknown —
never as $0.

The ledger estimates **net savings** versus running every accepted
cheap call on the strong model, minus what discarded cheap
proposals cost. It is labelled an estimate: the counterfactual
(what the strong model would have proposed, and how many steps it
would have taken) is unobservable.

## Cost caps

`--max-cost-usd` sets a hard total cap (the library also supports
per-role caps). Caps are checked before each call against known
spend: the call that crosses a cap completes — its cost is only
known afterwards — and the next call is refused, ending the run
`cost_budget_exhausted` with the numbers in the summary and the
event chain. The summary's `over_cap` flag says plainly when the
crossing call overshot.

A cap combined with unpriced models is refused at startup: a cap
you cannot measure is not a cap. `--allow-unpriced` overrides,
making the cap cover known spend only — stated, not silent.

## Usage

```bash
foundry routing demo     # offline proof with example prices
foundry routing rules
foundry routing explain --role reviewer --tool patch_file

foundry run "Fix the failing auth tests" --path ~/my-repo \
  --model strong-model \
  --cheap-model cheap-model \
  --cheap-input-price 0.15 --cheap-output-price 0.60 \
  --strong-input-price 2.50 --strong-output-price 10.00 \
  --max-cost-usd 5.00 \
  --team --mode approve --verify "python3 -m pytest -q"
```

Without `--cheap-model`, both tiers are `--model`: routing is
still recorded (discarded proposals, reasons, ledger), savings
are zero, and behaviour is one model deciding everything — the
pre-Day-6 semantics with receipts. `--strong-model` overrides
`--model` for the strong tier. Prices must be given as
input+output pairs per tier.
