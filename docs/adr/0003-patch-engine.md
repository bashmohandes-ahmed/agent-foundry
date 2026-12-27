# ADR 0003 — Patch engine: atomic transactions, bounded fuzz, journalled undo

Status: accepted (Day 2, 2026-12-27)

## Context

Day 1 patched one file at a time with exact anchors. A multi-file
change could half-land, a slightly stale anchor (re-indented code, a
typo) forced a full re-read cycle, and there was no way back from a
bad write except git — which the target workspace may not have.

## Decisions

1. **Plan-then-commit transactions.** All operations validate and
   apply in memory before any write; commit uses temp-file +
   `fsync` + `os.replace` per file and rolls back from byte
   snapshots on failure. A failed patch leaves the workspace
   untouched — proven by tests, including a simulated mid-commit
   disk failure.
2. **Fuzzy recovery is bounded and unique-or-fail.** Whitespace
   normalisation first, then similarity (≥0.85 multi-line, ≥0.92
   single-line, ≥0.05 margin over the runner-up). Ambiguity is an
   error with scores, never a guess. This trades a little recall for
   the guarantee that recovery never edits the wrong place silently.
3. **Undo is a byte journal, not inverse patches.** Storing exact
   before/after bytes (base64 in `.foundry/undo.json`, capped at
   50 transactions / 10 MB) makes undo byte-exact for CRLF, missing
   trailing newlines, creates and deletes — cases inverse-text
   patches get wrong. Undo refuses to clobber post-transaction edits
   unless forced.
4. **No new dependencies.** `difflib`, `hashlib`, `tempfile` from the
   standard library cover matching, transaction ids and atomic
   writes; the zero-runtime-dependency rule stands.

## Consequences

- `write_file`/`patch_file` are now transactions too, so everything
  the agent writes is undoable; a no-op write is refused instead of
  silently succeeding.
- Symlinked path components are refused for patching: `resolve()`
  follows links, so the engine checks the unresolved path.
- The journal lives in the workspace (`.foundry/`), so it travels
  with the repo and an operator can undo from the CLI later; it is
  excluded from indexing like the session log.
