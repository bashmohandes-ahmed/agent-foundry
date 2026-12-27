# Patch engine v2 (Day 2)

Every write the agent makes — `write_file`, `patch_file`, and the new
`apply_patch` — goes through one transaction engine
(`src/agent_foundry/patches.py`). Zero runtime dependencies.

## Atomic multi-file patches

`apply_patch` takes a list of operations and lands **all of them or
none**:

```json
{"tool": "apply_patch", "args": {"label": "rename helper", "ops": [
  {"path": "src/util.py", "old": "def old_name(", "new": "def new_name("},
  {"path": "src/main.py", "old": "old_name(", "new": "new_name("},
  {"path": "src/legacy.py", "action": "delete"},
  {"path": "src/new_module.py", "action": "create", "new": "..."}
]}}
```

Operation actions: `patch` (anchor replacement, the default),
`create` (must not exist), `delete` (must exist), `write`
(create-or-overwrite). Several operations may target the same file;
they apply sequentially in memory.

How atomicity is enforced:

1. **Plan** — every operation is validated and applied to in-memory
   byte snapshots first. Path escapes, symlinked components, binary
   (non-UTF-8) patch targets, oversized files (>2 MB), more than
   50 files / 200 operations, and no-op transactions all fail here,
   before a single byte is written.
2. **Commit** — each file is written via a temp file in the same
   directory + `fsync` + `os.replace` (mode preserved), so no file is
   ever half-written. If a write fails mid-commit, files already
   written are rolled back from their snapshots and directories the
   transaction created are pruned.
3. **Journal** — the transaction (exact before/after bytes, base64)
   is appended to `.foundry/undo.json`, capped at 50 transactions /
   10 MB, oldest dropped first.

Policy classifies `apply_patch` by checking **every** operation path
(secret-like paths and workspace escapes are hard-denied in all
modes), and `undo_patch`/`redo_patch` as writes (`patch_history` is
read-only).

## Fuzzy anchor recovery — recovery, never guessing

Anchors resolve in strict order:

1. **Exact unique** match. An anchor that appears more than once
   fails: add context. The engine never picks a spot.
2. **Whitespace-normalised** contiguous line match (indentation and
   internal spacing ignored). Must be unique; the replacement is
   re-indented to the file's actual indentation.
3. **Similarity** match (`difflib` ratio over normalised lines) at
   ≥0.85 for multi-line anchors, ≥0.92 for single-line, and the
   winner must beat the runner-up by ≥0.05. Otherwise it fails with
   the scores in the error so the model can re-read and retry.

Every operation reports how its anchor resolved (`exact` /
`whitespace` / `similarity`, score, line) in the tool result.
`allow_fuzzy: false` on an operation (or `patch_file`) disables
recovery entirely.

## Undo / redo

```bash
foundry patch-history <workspace>   # list transactions
foundry undo <workspace>            # byte-exact restore of the last one
foundry redo <workspace>
foundry undo <workspace> --force    # overwrite later edits too
```

Undo restores the exact journalled bytes: CRLF files, files without a
trailing newline, created files (deleted, created directories pruned)
and deleted files (recreated) all round-trip byte-exactly. If a file
changed after the transaction, undo **refuses** and leaves the stack
intact — `--force` is the explicit override. A new patch clears the
redo stack. The journal survives process restarts, so an operator can
undo an agent's transaction from the CLI afterwards.

Undo/redo are writes for the verification gate: after an undo the
agent must re-run its verify command before `finish`.
