# ADR 0005 — Worktree isolation: one task, one branch, pinned base

Status: accepted (Day 4, 2026-12-29)

## Context

Days 1–3 made a single run trustworthy (verification gate, atomic
patches, test intelligence), but every run shared one checkout.
Parallel tasks — the natural next step toward multi-agent roles on
Day 5 — would share the index, working tree and `HEAD`: one task's
uncommitted patch becomes another's baseline, and "the diff" stops
meaning anything.

## Decisions

1. **Linked worktrees, not clones or copies.** `git worktree add
   -b foundry/<slug>` shares the object store, is fast, and makes
   branch-per-task native git behaviour instead of Foundry
   bookkeeping. Worktrees live beside the repo, never inside it.
2. **Pinned base commit.** The base ref resolves to a commit at
   creation; diff review is always against that commit. A moving
   base branch cannot rewrite a review after the fact. The merge
   check, separately, tests the committed branch against the base
   branch's *current* state via `git merge-tree` and names
   conflicted files.
3. **Registry in the git common dir, reconciled with git.** Every
   linked worktree sees the same registry; `list` cross-checks
   `git worktree list --porcelain` and reports vanished directories
   as `missing`. Creation holds an `O_EXCL` lock file so parallel
   creators cannot claim the same id — proven by a threaded test.
4. **Dirty main checkout: report, never inherit.** Uncommitted work
   in the operator's checkout is listed in the creation result and
   excluded from the task. Silently carrying it over would make
   the task diff lie about what the task changed.
5. **Commit/remove refuse to lose work or leak secrets.** Commit
   rejects secret-like paths (policy pattern) and never stages
   `.foundry/`; remove rejects dirty worktrees and unmerged-branch
   deletion unless forced. Force exists, but it is always explicit.
6. **Summaries state only measured facts.** Verification appears
   in a PR summary only when the operator supplies it. Generating
   a plausible "tests pass" line would break the Day-1 proof rule.
7. **No new dependencies.** `subprocess` git plumbing plus the
   standard library; git itself is the only external requirement
   (≥ 2.38 for the merge check).

## Consequences

- Day 5's planner/coder/reviewer roles can each work in isolation
  and hand over branches instead of shared mutable state.
- Review becomes a branch diff against a known base — the same
  artefact a human reviewer would open as a pull request.
- Operators must commit before the merge check means anything;
  the summary states that limit instead of hiding it.
