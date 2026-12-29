# Worktree isolation (Day 4)

One task, one worktree, one branch. Parallel tasks in a single
checkout share the index, the working tree and `HEAD`, so one task's
half-finished patch becomes another task's starting point. Agent
Foundry instead creates a linked git worktree per task on its own
`foundry/<slug>` branch, pinned to a base commit. The main checkout
is never touched by a task, and two tasks editing the same file
cannot see each other.

## Commands

```bash
foundry worktree create "Fix auth bug" --path ~/my-repo --base main
foundry worktree list   --path ~/my-repo [--json] [--all]
foundry worktree diff   fix-auth-bug --path ~/my-repo [--json]
foundry worktree summary fix-auth-bug --path ~/my-repo \
    --verification "python3 -m unittest — 105 tests, OK"
foundry worktree commit fix-auth-bug -m "Fix auth bug" --path ~/my-repo
foundry worktree remove fix-auth-bug --path ~/my-repo [--delete-branch] [--force]
foundry worktree prune  --path ~/my-repo

# Or run a task isolated from the start (worktree kept for review):
foundry run "Fix auth bug" --path ~/my-repo --model <model> \
    --worktree --base main --verify "python3 -m pytest -q"
```

Worktrees live beside the repo (`<repo>.foundry-worktrees/<id>/` by
default), never inside it, so they cannot pollute the main
checkout's status. The registry (`foundry-worktrees.json`) lives in
the git common directory, shared by every linked worktree, and is
reconciled against `git worktree list`: a deleted directory reports
as `missing`, never as healthy.

## Guarantees

- **No collisions.** Creation is serialised with a lock file in the
  common dir; concurrent creators claiming the same task title get
  distinct ids/branches/paths (`fix-auth-bug`, `fix-auth-bug-2`, …).
- **Pinned base.** The base ref is resolved to a commit at creation
  and recorded. Diff review is always against that commit, so later
  movement on the base branch does not rewrite the review. Option-
  like or unresolvable refs are rejected before git runs; an empty
  repository (no `HEAD`) is refused with a clear error.
- **Dirty main checkout is reported, not carried over.** Uncommitted
  changes in the main checkout are listed in the creation result
  (`base_dirty`) and are *not* present in the task worktree.
- **Complete diff review.** Committed, staged, unstaged and
  untracked changes appear together with per-file insertions/
  deletions; `.foundry/` session state is excluded. The unified
  diff is capped and truncation is flagged, never silent.
- **Honest PR summary.** Title, changes, commits, totals and a
  merge check (`git merge-tree`, committed branch vs the base
  branch's current state, conflicts named) are generated from the
  repository. Verification is stated only when the operator passes
  `--verification`; otherwise the summary says it was not recorded.
  This module never invents a passing test run.
- **Safe commit.** `commit` stages everything except `.foundry/`,
  refuses secret-like paths (the policy engine's pattern: `.env`,
  `*.pem`, `credentials*`, …), unstages again on refusal, and
  commits nothing. An empty change set or message is an error.
- **Safe remove.** A dirty worktree is refused unless `--force`;
  deleting a branch with unmerged commits needs `--force` too
  (`git branch -d` semantics first). The branch is kept by default
  so finished work survives worktree cleanup.

## Agent integration

`foundry run --worktree` creates the worktree, runs the agent
inside it, and keeps it for review. The evidence bundle carries
`worktree: {id, branch, path, base_ref, base_commit}`. Inside the
run the agent has a read-only `worktree_status` tool (its own diff
vs the pinned base), allowed in every policy mode including
`observe`. Task metadata is stored in `.foundry/task.json` inside
the worktree and is never committed.

## Limits

- Requires git ≥ 2.38 for `git merge-tree --write-tree` (merge
  check); worktree creation itself works on much older git.
- The merge check covers committed work only — uncommitted files
  are not merged until committed, and the summary says so.
- Rename detection in the per-file table follows `git diff
  --numstat` output verbatim.
