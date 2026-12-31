# Persistent memory (Day 7)

An agent with no memory re-explores the same repo every run: where
the tests live, which command verifies, what already failed. Day 7
gives each repo a durable, inspectable memory at
`.foundry/memory.json` — plain JSON the operator can read, edit, or
delete. When a task runs in a worktree, memory lives in the **main
repo**, so it survives worktree removal and is shared across tasks.

## Three kinds, nothing else

| Kind | Meaning | Example |
|---|---|---|
| `fact` | measured repo truth | "calc.py add() must return a + b; verify with `python3 -m unittest -q`" |
| `decision` | a choice and its reason | "storage is postgres, not sqlite, because of concurrent writers" |
| `lesson` | a failure and what it taught | "reviewer blocked: return 5 hardcodes the test expectation" |

Free-form journaling is refused by shape: text is capped at 1000
chars, tags at 12, file references at 20, and the store itself at
500 entries with deterministic pruning (superseded first, then
least-reinforced/used, oldest).

## Retrieval: by relevance, capped, explained

At the start of every run the engine scores active entries against
the task — deterministic lexical overlap over text, tags, and file
paths, lessons boosted for failure-shaped tasks, small
recency/reinforcement bonuses that can never retrieve an irrelevant
entry on their own. At most **8 entries / ~1200 estimated tokens**
are injected (`--memory-items` / `--memory-tokens`), each with its
score and reasons in the evidence and a `memory_retrieved` event in
the hash-chained log.

Retrieved memory is labelled a **hint to verify**, never proof: the
verification gate still decides `done`. Entries pointing at files
that no longer exist are flagged `stale_files` and down-ranked
instead of being silently trusted.

## Who writes memory

- **The engine**: a verified finish stores a fact (task, summary,
  verify command, changed files); any other run end stores a lesson
  (status, summary, first error); a reviewer block stores each
  blocking finding as a lesson. Planner/reviewer phases do not
  journal.
- **The model**: `remember{kind,text,tags,files,key}` — a write,
  gated by policy; only the coder role owns it. `recall_memory`
  is read-only for every role and counts as cheap-tier research
  for model routing. A cheap model proposing `remember` is
  discarded and re-asked to the strong model, like any write.
- **The operator**: `foundry memory add|list|search|forget|stats`.

Re-storing the same kind+text **reinforces** the existing entry
(merging tags/files) instead of duplicating it. Storing with a
`key` **supersedes** the previous active entry with that key —
decisions can change while history stays inspectable
(`foundry memory list --all`); retrieval only sees the active one.

## Safety

- Secret-like content or secret-like file paths are refused at the
  policy layer and again in the store; the refusal never echoes
  the value.
- Writes are atomic (temp file + rename). A corrupt store is
  quarantined to `memory.json.corrupt-<ts>` and reported in the
  evidence (`recovered_from_corrupt`) — never silently overwritten.
- Memory failures never fail a run: retrieval/record errors are
  logged (`memory_error`) and the run continues without memory.
- `--no-memory` (or `memory=False`) disables retrieval and
  recording entirely; nothing is read or written.

## Proof

```bash
foundry memory demo
```

Run 1 explores a broken module, remembers the fix and the verify
command, patches, verifies (6 steps). The bug is reintroduced;
run 2 retrieves the stored fact and finishes verified in 3 steps.
The demo provider is a deterministic offline mock that patches
immediately only when the injected memory names the fix — it
measures what the stored fact saves, and claims nothing about a
real model's behaviour.
