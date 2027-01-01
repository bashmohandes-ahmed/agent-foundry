# Agent Foundry

**A verification-first autonomous coding agent, designed for agents — not dashboards.**

Most coding agents optimise for a human watching a chat window. Agent Foundry
optimises for the thing actually doing the work: a model with a finite token
budget, no memory between runs, and a tendency to claim success early. Every
design decision follows from that.

## Why it is different

| Problem with chat-first agents | Agent Foundry answer |
|---|---|
| "Done!" with no proof | **Verification gate** — `finish` is rejected until the verify command passes *after* the last write |
| Session history can be edited or lost | **Hash-chained event log** — every step is an append-only, tamper-evident event; replay reconstructs the run |
| Model talks its way into risky actions | **Policy engine outside the model** — observe / approve / auto modes, command allowlist, secret paths are never read or written, destructive patterns hard-denied in every mode |
| Context windows stuffed with whole repos | **Token-budgeted context packing** — local symbol index ranks files by task relevance; history is packed deterministically under a hard budget |
| Runaway cost | **Step + token budgets** that stop the loop cleanly, with a token ledger in the evidence |
| Vague final messages | **Evidence bundle** — diff, git status, verify result, token spend, and session chain head returned together |

## Quick start (no API key)

```bash
pip install -e .
foundry demo          # fixes a failing module end-to-end, tests verify it
foundry index . --task "fix invoice generation"
foundry replay <workspace>   # audit a previous session, verify the chain
foundry lab run              # software engineer lab: 3 experiments, scored
foundry gates .              # 7 review gates before production
foundry build                # full-system builder demo: blueprint + gates
foundry undo .               # byte-exact undo of the last patch transaction
foundry patch-history .      # list undo/redo transactions
foundry tests discover .     # test commands per stack, with evidence
foundry tests affected . --changed src/calc.py   # only affected tests
foundry tests run . --changed src/calc.py --repeats 3  # flake check
foundry worktree create "Fix auth" --path . --base main  # isolated task branch
foundry worktree summary fix-auth --path .        # PR-ready summary
foundry team demo      # planner/coder/reviewer: reviewer blocks a bad patch
foundry team roles     # role tools, budgets, policies
foundry routing demo   # cheap reads, strong writes, priced ledger
foundry routing rules  # the routing rules, with reasons
foundry memory demo    # second run uses stored facts, fewer steps
foundry memory search "auth tests" .   # relevant repo memory
foundry plugins demo    # web search + docs fetch through the gate
foundry plugins fetch https://docs.python.org/3/ --yes
```

## Run a real task

```bash
export OPENAI_API_KEY=...        # any OpenAI-compatible endpoint works
foundry run "Fix the failing auth tests" \
  --path ~/my-repo --model gpt-4o \
  --mode approve --verify "python3 -m pytest -q" \
  --max-steps 40 --max-tokens 200000
```

Local models work too: point `--base-url` at Ollama's OpenAI shim
(`http://localhost:11434/v1`) with e.g. `--model qwen2.5-coder`.

## Architecture

```
task ──► indexer (symbols/imports, relevance ranking)
       ──► context packer (deterministic, token-budgeted)
       ──► provider (mock | any OpenAI-compatible model) ── JSON action
       ──► policy engine (risk classification, approval gates)
       ──► tools (read / exact patch / search / sandboxed exec / git)
       ──► verification gate ──► evidence bundle
       └─► every step appended to the hash-chained event log
```

Zero runtime dependencies: Python 3.11+ standard library only.

## The Software Engineer Lab

`foundry lab run` puts the agent to work as an engineer in a team:
**Planner** writes the plan and acceptance criteria, **Coder** (the agent
loop) implements under policy + verification gates, **Reviewer** checks
test files were not weakened, no secrets leaked, and the session chain
is intact, **Tester** re-runs the tests outside the agent, and a fixed
100-point rubric scores the result. Three seeded experiments (bug fix,
feature-from-spec, input hardening) run offline with a deterministic
mock; `--model` measures a real model on the identical rubric, and
`--spec` runs your own experiment. See [docs/LAB.md](docs/LAB.md).

## Seven gates + full-system builder

Nothing reaches production on one opinion: every change passes **7
review gates** — requirements, architecture, correctness, tests,
security, reliability, release — each owned by a different reviewer
role, with findings recorded in the hash-chained log and bounded
fix-and-retry loops. On top of that, the **full-system builder**
decomposes a brief into milestones and component tasks, assigns Lab
roles, builds and verifies component by component, and gates every
milestone. The flagship example workload is an app-marketplace-class
platform blueprint (catalog, search, ranking, review integrity,
privacy labels, accounts, payments, admin, API, deployment) — generic
machinery for producing such a system A-to-Z, not a shipped store and
no affiliation with any store operator. See
[docs/GATES_AND_BUILDER.md](docs/GATES_AND_BUILDER.md).

## Patch engine v2

Every write is an **atomic transaction**: `apply_patch` lands a
multi-file change (patch/create/delete/write operations) all-or-none —
operations validate in memory first, commit by temp-file + rename,
and roll back on failure, so a failed patch leaves the workspace
untouched. Anchors resolve exact-first, then by unique
whitespace-normalised or similarity recovery (ambiguity always
fails; the engine never guesses). Each transaction is journalled
with exact before/after bytes, giving **byte-exact undo/redo**
(`foundry undo|redo|patch-history`) that refuses to clobber later
edits unless forced. See [docs/PATCH_ENGINE.md](docs/PATCH_ENGINE.md).

## Test intelligence

`foundry tests discover` derives the test command per stack from repo
evidence (package.json scripts, pytest config, go.mod, Cargo.toml,
pom.xml, …) and shows that evidence. `foundry tests affected` selects
only the tests a change can reach — reverse-dependency closure over a
parsed import graph (Python AST, JS/TS imports, Go package rule) plus
naming conventions, each selection with its reasons — and escalates
to the full suite, saying why, when selection cannot be trusted
(config change, deleted module, uncovered code). `foundry tests run
--repeats N` detects flaky tests: a fail-then-pass is **flaky, never
verified** (exit 3), with per-test history in
`.foundry/test-history.json`. An affected-only pass is fast feedback;
it never satisfies the verification gate. See
[docs/TEST_INTELLIGENCE.md](docs/TEST_INTELLIGENCE.md).

## Worktree isolation

Every task can run in its own linked git worktree on its own
`foundry/<slug>` branch, pinned to a base commit (`foundry run
--worktree`, or `foundry worktree create|list|diff|summary|commit|
remove|prune`). The main checkout is never touched, parallel tasks
editing the same file cannot collide, and concurrent creators are
serialised so ids/branches/paths never clash. Diff review against
the pinned base covers committed and uncommitted work plus
untracked files; the PR-ready summary includes a `git merge-tree`
merge check with conflicts named, and states verification only when
the operator supplies it. Commit refuses secret-like paths; remove
refuses dirty worktrees and unmerged-branch deletion unless forced.
See [docs/WORKTREES.md](docs/WORKTREES.md).

## Multi-agent roles

`foundry run --team` splits a run into **planner / coder /
reviewer** with separation enforced by the engine: planner and
reviewer are read-only (observe policy forced, whatever the
operator mode), the coder is the only writer and still faces the
verification gate, and only the reviewer may `submit_review`.
Each role has its own step/token budget, cumulative across
revision rounds. The planner's JSON plan declares the file scope;
the reviewer judges the measured snapshot diff — not the coder's
summary — and a blocking verdict sends findings back to the coder
for bounded revisions. Still blocked means `blocked_by_reviewer`,
never done, even with green tests. Deterministic guardrails
(secret-like added content, deleted test file, out-of-scope
change, empty diff, unverified result) override a model approve.
`foundry team demo` proves it offline: a hardcoded patch that
passes the tests is blocked, revised, then approved. See
[docs/MULTI_AGENT.md](docs/MULTI_AGENT.md).

## Model routing + cost ledger

Search/read steps run on a **cheap model**; consequences run on
the **strong model** — enforced by the engine, not requested in a
prompt. If the cheap model proposes a write, an exec, `finish`, a
plan or a review, the proposal is **discarded unexecuted** and the
strong model is re-asked; its action is authoritative. The
reviewer is always strong, as are recovery after a failure,
reviewer-revision rounds, and large contexts. A strong-model
failure ends the run — a write or review is never silently
downgraded to save money. Every call (accepted, discarded,
failed) lands in a **per-role cost ledger** in integer micro-USD
with its routing reason, in the evidence bundle and the
hash-chained log; prices are operator-supplied, unpriced models
report unknown cost (never $0), hard caps stop the run as
`cost_budget_exhausted`, and estimated net savings vs all-strong
are labelled an estimate. `foundry routing demo` proves it
offline; `foundry run --cheap-model … --max-cost-usd …` composes
with `--team`. See [docs/MODEL_ROUTING.md](docs/MODEL_ROUTING.md).

## Persistent memory

Each repo keeps a durable memory at `.foundry/memory.json` (the main
repo, when a task runs in a worktree): **facts** (measured repo
truth), **decisions** (a choice and its reason), and **lessons**
(failures and what they taught) — nothing else, shape-capped and
secret-refusing. At run start the engine retrieves by deterministic
relevance (text/tags/files, reasons returned), hard-capped at 8
entries / ~1200 tokens, injected as **hints to verify**, never
proof; entries pointing at deleted files are flagged stale and
down-ranked. The engine records outcomes itself — verified finish
→ fact, failed run → lesson, reviewer block → lessons — the coder
may `remember` through the write gate, every role may
`recall_memory` read-only, and the operator manages it with
`foundry memory add|list|search|forget|stats` (`--no-memory`
opts out). Re-storing reinforces instead of duplicating; a keyed
entry supersedes its predecessor. `foundry memory demo` proves it
offline: run 1 explores and remembers (6 steps), the bug returns,
run 2 retrieves the fact and finishes verified in 3. See
[docs/MEMORY.md](docs/MEMORY.md).

## Browser/tool plugins

The agent can research outside the repo — `web_search` and
`fetch_url` (docs fetch with HTML→text extraction) — but network
is **its own policy axis**, because a fetch is read-only yet can
exfiltrate through its query/URL: `--network off` (nothing leaves
the machine), `ask` (default; a human approves each call, even in
auto mode), or `allow` (operator pre-approved research). Observe
mode may research through the gate without gaining writes;
`--no-plugins` removes the tools. Model-chosen URLs are untrusted:
http/https + ports 80/443 only, no credentials, host must resolve
exclusively to public addresses (SSRF), every redirect hop
re-validated, credential-named query parameters refused, size/
timeout/content-type caps, and fetched text secret-redacted and
labelled **untrusted data, never instructions** — the verification
gate is unchanged. Every proposal logs its policy verdict;
executed and denied calls are hash-chained events with an evidence
ledger. `foundry plugins demo` proves it offline against a fixture
transport. See [docs/PLUGINS.md](docs/PLUGINS.md).

## Status

Day 8 of a 15-day build (see [ROADMAP.md](ROADMAP.md)): core loop, policy,
event log, indexer, context packer, providers, CLI, the Software Engineer
Lab, the 7 review gates + full-system builder, the patch engine v2
(atomic multi-file patches, fuzzy anchors, byte-exact undo), test
intelligence (discovery, affected-test selection, flaky detection),
git worktree isolation (one task, one worktree, one branch; diff review
and PR-ready summaries), multi-agent roles (planner/coder/
reviewer with separate budgets and policies; the reviewer can block
a patch), model routing with a per-role cost ledger (cheap
research, strong write/review, hard cost caps), and persistent
memory (repo facts/decisions/lessons retrieved by relevance,
capped), and browser/tool plugins (web search + docs fetch behind
the network gate, SSRF-hardened, untrusted-labelled) are working —
230 tests green. Sandbox hardening, a web UI, and the benchmark
harness land in the following days —
each day ships tested, working code.

## Author

Ahmed Farag — [Portfolio](https://bashmohandes-ahmedgithubio.vercel.app) ·
[GitHub](https://github.com/bashmohandes-ahmed) ·
[LinkedIn](https://www.linkedin.com/in/ahmed-f-208266329/) ·
[LeetCode](https://leetcode.com/u/bashmohandes-ahmed/)

Open to internships and referrals. Independent project; not affiliated with
any existing agent framework — all code is original.

## Licence

Copyright © 2026 Ahmed Farag. **All Rights Reserved.**

Agent Foundry is proprietary software. No licence is granted to use, copy,
modify, distribute, sublicense, sell, or create derivative works from this
project, in whole or in part, without the copyright holder's prior written
permission. See [LICENSE](LICENSE) for the full terms. For licensing
enquiries: ahmed.u.farag@gmail.com
