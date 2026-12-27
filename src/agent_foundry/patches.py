# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Patch engine v2: atomic multi-file patches, fuzzy anchors, undo.

Design rules (Day 2 of the roadmap):

- **Atomic**: every operation is planned and validated in memory before
  a single byte is written. If any operation fails, the workspace is
  untouched. If a write fails half-way through the commit phase, the
  files already written are rolled back from byte snapshots.
- **Fuzzy anchor recovery, never guessing**: an exact unique anchor is
  always preferred. When the exact anchor is absent, two deterministic
  recovery strategies may apply — whitespace-normalised line matching,
  then similarity matching above a strict threshold. Both require a
  *unique* winner; an ambiguous recovery fails loudly and changes
  nothing. An exact anchor that appears more than once also fails:
  the caller must add context instead of the engine picking a spot.
- **Byte-exact undo/redo**: each committed transaction journals the
  exact before/after bytes of every touched file under
  ``.foundry/undo.json`` (base64), so undo restores CRLF files, files
  without a trailing newline, created files (deleted again) and
  deleted files (recreated) exactly. Undo refuses to clobber a file
  that changed after the transaction unless ``force=True``.
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MAX_OPS = 200
MAX_FILES = 50
MAX_FILE_BYTES = 2_000_000
MAX_JOURNAL_BYTES = 10_000_000
MAX_TRANSACTIONS = 50
SIMILARITY_THRESHOLD = 0.85
SINGLE_LINE_THRESHOLD = 0.92
SIMILARITY_MARGIN = 0.05

ACTIONS = ("patch", "create", "delete", "write")


class PatchError(Exception):
    """A patch transaction failed; the workspace was left untouched
    (or rolled back) — the message says which operation and why."""


@dataclass
class PatchOp:
    path: str
    action: str = "patch"          # patch | create | delete | write
    old: str | None = None         # anchor for action="patch"
    new: str | None = None         # replacement / created / written content
    allow_fuzzy: bool = True

    @classmethod
    def from_dict(cls, raw) -> "PatchOp":
        if isinstance(raw, PatchOp):
            return raw
        if not isinstance(raw, dict):
            raise PatchError(f"patch operation must be an object, got {type(raw).__name__}")
        path = raw.get("path")
        if not isinstance(path, str) or not path.strip():
            raise PatchError("patch operation needs a non-empty string 'path'")
        action = raw.get("action", "patch")
        if action not in ACTIONS:
            raise PatchError(f"unknown patch action {action!r} for {path} "
                             f"(expected one of {', '.join(ACTIONS)})")
        old, new = raw.get("old"), raw.get("new")
        if action == "patch":
            if not isinstance(old, str) or old == "":
                raise PatchError(f"patch on {path} needs a non-empty string 'old' anchor")
            if not isinstance(new, str):
                raise PatchError(f"patch on {path} needs a string 'new'")
        if action in ("create", "write") and not isinstance(new, str):
            raise PatchError(f"{action} on {path} needs a string 'new' content")
        return cls(path=path, action=action, old=old, new=new,
                   allow_fuzzy=bool(raw.get("allow_fuzzy", True)))


@dataclass
class _FilePlan:
    path: str
    before: bytes | None           # None = did not exist
    after: bytes | None            # None = deleted
    anchors: list[dict] = field(default_factory=list)


def _sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _diff(path: str, before: bytes | None, after: bytes | None) -> str:
    b = (before or b"").decode("utf-8", errors="replace")
    a = (after or b"").decode("utf-8", errors="replace")
    return "".join(difflib.unified_diff(
        b.splitlines(keepends=True), a.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}"))[:8000]


def _atomic_write(target: Path, data: bytes) -> None:
    """Write via a temp file in the same directory + os.replace, so a
    crash never leaves a half-written file. Preserves the file mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".foundry-tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- fuzzy anchors

def _normalise(line: str) -> str:
    return re.sub(r"\s+", " ", line.strip())


def _indent_of(lines: list[str]) -> str:
    for line in lines:
        if line.strip():
            return line[:len(line) - len(line.lstrip())]
    return ""


def _reindent(new: str, anchor_lines: list[str], matched_lines: list[str]) -> str:
    """Shift the replacement block from the anchor's indentation to the
    indentation actually present in the file."""
    anchor_indent, matched_indent = _indent_of(anchor_lines), _indent_of(matched_lines)
    if anchor_indent == matched_indent:
        return new
    out = []
    for line in new.split("\n"):
        if not line.strip():
            out.append(line)
        elif anchor_indent and line.startswith(anchor_indent):
            out.append(matched_indent + line[len(anchor_indent):])
        elif not anchor_indent:
            out.append(matched_indent + line)
        else:
            out.append(line)
    return "\n".join(out)


def _splice(text: str, start_line: int, span: int, replacement: str) -> str:
    """Replace ``span`` lines starting at ``start_line`` (0-based),
    preserving the file's newline style and trailing-newline shape."""
    lines = text.splitlines(keepends=True)
    matched = lines[start_line:start_line + span]
    newline = "\r\n" if any(l.endswith("\r\n") for l in lines) else "\n"
    repl = replacement.replace("\r\n", "\n")
    if newline == "\r\n":
        repl = repl.replace("\n", "\r\n")
    matched_had_newline = bool(matched) and matched[-1].endswith(("\n", "\r"))
    if matched_had_newline and repl and not repl.endswith(("\n", "\r")):
        repl += newline
    if not matched_had_newline and repl.endswith("\r\n"):
        repl = repl[:-2]
    elif not matched_had_newline and repl.endswith("\n"):
        repl = repl[:-1]
    return "".join(lines[:start_line]) + repl + "".join(lines[start_line + span:])


def _find_anchor(text: str, old: str, new: str, path: str,
                 allow_fuzzy: bool) -> tuple[str, dict]:
    """Return (updated_text, anchor_report) or raise PatchError."""
    count = text.count(old)
    if count == 1:
        return text.replace(old, new, 1), {"method": "exact", "score": 1.0}
    if count > 1:
        raise PatchError(
            f"patch anchor appears {count} times in {path}; add context "
            "so it is unique (the engine never picks a spot for you)")
    if not allow_fuzzy:
        raise PatchError(f"patch anchor not found in {path} (fuzzy recovery disabled)")

    file_lines = text.splitlines()
    anchor_lines = old.splitlines()
    if not anchor_lines or not any(l.strip() for l in anchor_lines):
        raise PatchError(f"patch anchor not found in {path}")
    span = len(anchor_lines)
    anchor_norm = [_normalise(l) for l in anchor_lines]

    # Strategy 1: whitespace-normalised contiguous line match.
    hits = [i for i in range(len(file_lines) - span + 1)
            if [_normalise(l) for l in file_lines[i:i + span]] == anchor_norm]
    if len(hits) == 1:
        i = hits[0]
        repl = _reindent(new, anchor_lines, file_lines[i:i + span])
        return _splice(text, i, span, repl), {
            "method": "whitespace", "score": 1.0, "line": i + 1}
    if len(hits) > 1:
        raise PatchError(
            f"fuzzy anchor matches {len(hits)} places in {path} after "
            "whitespace normalisation; add context so it is unique")

    # Strategy 2: similarity match with a strict threshold and a unique
    # winner separated from the runner-up by a margin.
    threshold = SINGLE_LINE_THRESHOLD if span == 1 else SIMILARITY_THRESHOLD
    anchor_blob = "\n".join(anchor_norm)
    scored = []
    for i in range(len(file_lines) - span + 1):
        blob = "\n".join(_normalise(l) for l in file_lines[i:i + span])
        if not blob.strip():
            continue
        ratio = difflib.SequenceMatcher(None, anchor_blob, blob).ratio()
        if ratio >= threshold:
            scored.append((ratio, i))
    scored.sort(reverse=True)
    if scored:
        best_ratio, best_i = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        if best_ratio - runner_up >= SIMILARITY_MARGIN:
            repl = _reindent(new, anchor_lines, file_lines[best_i:best_i + span])
            return _splice(text, best_i, span, repl), {
                "method": "similarity", "score": round(best_ratio, 3),
                "line": best_i + 1}
        raise PatchError(
            f"fuzzy anchor in {path} is ambiguous: best similarity "
            f"{best_ratio:.3f}, runner-up {runner_up:.3f} "
            f"(margin {SIMILARITY_MARGIN} required); add context")
    raise PatchError(
        f"patch anchor not found in {path}, and no unique fuzzy match "
        f"above similarity {threshold}; re-read the file")


# ---------------------------------------------------------------- engine

class PatchEngine:
    """Atomic transactions + persistent undo/redo for one workspace root.

    ``resolve`` maps a workspace-relative path to an absolute Path and
    raises on escape; the Workspace class supplies it so policy/path
    rules stay in one place.
    """

    def __init__(self, root: Path, resolve):
        self.root = Path(root)
        self._resolve = resolve
        self.journal_path = self.root / ".foundry" / "undo.json"

    # -- journal ------------------------------------------------------
    def _load_journal(self) -> dict:
        if not self.journal_path.is_file():
            return {"version": 1, "seq": 0, "undo": [], "redo": []}
        try:
            data = json.loads(self.journal_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PatchError(f"undo journal is unreadable ({exc}); "
                             "refusing to patch without a trustworthy undo stack") from exc
        if not isinstance(data, dict) or data.get("version") != 1 \
                or not isinstance(data.get("undo"), list) \
                or not isinstance(data.get("redo"), list):
            raise PatchError("undo journal has an unknown format; refusing to patch")
        return data

    def _save_journal(self, journal: dict) -> None:
        journal["undo"] = journal["undo"][-MAX_TRANSACTIONS:]
        journal["redo"] = journal["redo"][-MAX_TRANSACTIONS:]
        while len(json.dumps(journal).encode()) > MAX_JOURNAL_BYTES \
                and (len(journal["undo"]) > 1 or journal["redo"]):
            # Drop the oldest history first; never drop the newest undo.
            if journal["redo"]:
                journal["redo"].pop(0)
            else:
                journal["undo"].pop(0)
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.journal_path,
                      (json.dumps(journal, indent=1) + "\n").encode())

    # -- planning -----------------------------------------------------
    def _read_current(self, rel: str) -> bytes | None:
        # Check the unresolved path: resolve() follows symlinks, which
        # would hide them. Any symlinked component is refused, so a
        # patch can never write outside the tree the operator sees.
        probe = self.root
        for part in Path(rel).parts:
            if part in ("", ".", ".."):
                continue
            probe = probe / part
            if probe.is_symlink():
                raise PatchError(f"refusing to patch through a symlink: {rel}")
        target = self._resolve(rel)
        if target.is_dir():
            raise PatchError(f"path is a directory: {rel}")
        if not target.exists():
            return None
        data = target.read_bytes()
        if len(data) > MAX_FILE_BYTES:
            raise PatchError(f"{rel} is {len(data)} bytes; patch limit is "
                             f"{MAX_FILE_BYTES}")
        return data

    def _plan(self, ops: list[PatchOp]) -> dict[str, _FilePlan]:
        plans: dict[str, _FilePlan] = {}
        for op in ops:
            plan = plans.get(op.path)
            if plan is None:
                if len(plans) >= MAX_FILES:
                    raise PatchError(f"transaction touches more than {MAX_FILES} files")
                before = self._read_current(op.path)
                plan = _FilePlan(path=op.path, before=before, after=before)
                plans[op.path] = plan
            current = plan.after
            if op.action == "create":
                if current is not None:
                    raise PatchError(f"create failed: {op.path} already exists")
                plan.after = op.new.encode()
                plan.anchors.append({"method": "create", "score": 1.0})
            elif op.action == "delete":
                if current is None:
                    raise PatchError(f"delete failed: {op.path} does not exist")
                plan.after = None
                plan.anchors.append({"method": "delete", "score": 1.0})
            elif op.action == "write":
                plan.after = op.new.encode()
                plan.anchors.append({"method": "write", "score": 1.0})
            else:  # patch
                if current is None:
                    raise PatchError(f"patch failed: {op.path} does not exist")
                try:
                    text = current.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PatchError(f"patch failed: {op.path} is not UTF-8 text") from exc
                updated, report = _find_anchor(text, op.old, op.new,
                                               op.path, op.allow_fuzzy)
                plan.after = updated.encode()
                plan.anchors.append(report)
            if plan.after is not None and len(plan.after) > MAX_FILE_BYTES:
                raise PatchError(f"{op.path} would exceed {MAX_FILE_BYTES} bytes")
        changed = {p: plan for p, plan in plans.items() if plan.before != plan.after}
        if not changed:
            raise PatchError("patch transaction changes nothing; refusing a no-op")
        return changed

    # -- commit / rollback --------------------------------------------
    def _commit(self, plans: dict[str, _FilePlan]) -> list[str]:
        """Write every planned file; on any failure roll back the ones
        already written. Returns directories created along the way."""
        created_dirs: list[str] = []
        done: list[_FilePlan] = []
        try:
            for plan in plans.values():
                target = self._resolve(plan.path)
                parent = target.parent
                missing = []
                while not parent.exists() and parent != self.root:
                    missing.append(parent)
                    parent = parent.parent
                created_dirs.extend(
                    str(d.relative_to(self.root)) for d in reversed(missing))
                if plan.after is None:
                    target.unlink()
                else:
                    _atomic_write(target, plan.after)
                done.append(plan)
        except BaseException as exc:
            rollback_errors = []
            for plan in reversed(done):
                target = self._resolve(plan.path)
                try:
                    if plan.before is None:
                        target.unlink(missing_ok=True)
                    else:
                        _atomic_write(target, plan.before)
                except OSError as rb_exc:  # pragma: no cover - double fault
                    rollback_errors.append(f"{plan.path}: {rb_exc}")
            self._prune_dirs(created_dirs)
            msg = f"commit failed ({exc}); transaction rolled back"
            if rollback_errors:  # pragma: no cover - double fault
                msg += "; rollback errors: " + "; ".join(rollback_errors)
            raise PatchError(msg) from exc
        return created_dirs

    def _prune_dirs(self, rel_dirs: list[str]) -> None:
        for rel in sorted(rel_dirs, key=lambda p: p.count("/"), reverse=True):
            try:
                (self.root / rel).rmdir()  # only succeeds when empty
            except OSError:
                pass

    # -- public API -----------------------------------------------------
    def apply(self, raw_ops, label: str = "") -> dict:
        if isinstance(raw_ops, (dict, PatchOp)):
            raw_ops = [raw_ops]
        if not isinstance(raw_ops, list) or not raw_ops:
            raise PatchError("apply_patch needs a non-empty list of operations")
        if len(raw_ops) > MAX_OPS:
            raise PatchError(f"transaction has more than {MAX_OPS} operations")
        ops = [PatchOp.from_dict(o) for o in raw_ops]
        journal = self._load_journal()          # fail before touching files
        plans = self._plan(ops)                 # all validation happens here
        created_dirs = self._commit(plans)      # only now bytes move
        journal["seq"] = int(journal.get("seq", 0)) + 1
        txn = {
            "seq": journal["seq"],
            "id": hashlib.sha256(json.dumps(
                [[p.path, _sha(p.before), _sha(p.after)] for p in plans.values()],
                sort_keys=True).encode()).hexdigest()[:16],
            "label": label or f"{len(ops)} operation(s)",
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "created_dirs": created_dirs,
            "files": [{
                "path": p.path,
                "before_b64": None if p.before is None
                              else base64.b64encode(p.before).decode(),
                "after_b64": None if p.after is None
                             else base64.b64encode(p.after).decode(),
                "before_sha256": _sha(p.before),
                "after_sha256": _sha(p.after),
            } for p in plans.values()],
        }
        journal["undo"].append(txn)
        journal["redo"] = []                    # a new patch clears redo
        try:
            self._save_journal(journal)
        except OSError as exc:  # files changed but undo not journalled: say so
            raise PatchError(
                f"files were written but the undo journal could not be saved "
                f"({exc}); undo is unavailable for this transaction") from exc
        return {
            "transaction": txn["id"], "seq": txn["seq"], "label": txn["label"],
            "files_changed": [p.path for p in plans.values()],
            "anchors": {p.path: p.anchors for p in plans.values()},
            "diff": "".join(_diff(p.path, p.before, p.after)
                            for p in plans.values()),
            "undo_depth": len(journal["undo"]),
        }

    def _restore(self, txn: dict, direction: str, force: bool) -> dict:
        """direction='undo' restores before-bytes; 'redo' after-bytes."""
        src_key, dst_key = ("after", "before") if direction == "undo" \
            else ("before", "after")
        # Conflict check first: nothing moves if any file drifted.
        staged = []
        for f in txn["files"]:
            current = self._read_current(f["path"])
            if _sha(current) != f[f"{src_key}_sha256"] and not force:
                raise PatchError(
                    f"{direction} refused: {f['path']} changed after "
                    f"transaction {txn['id']} ({txn['label']!r}); "
                    "pass force=true to overwrite it anyway")
            raw = f[f"{dst_key}_b64"]
            staged.append(_FilePlan(
                path=f["path"], before=current,
                after=None if raw is None else base64.b64decode(raw)))
        plans = {p.path: p for p in staged if p.before != p.after}
        if plans:
            self._commit(plans)
        if direction == "undo":
            self._prune_dirs(txn.get("created_dirs", []))
        return {"transaction": txn["id"], "label": txn["label"],
                "files_restored": [p.path for p in staged]}

    def undo(self, force: bool = False) -> dict:
        journal = self._load_journal()
        if not journal["undo"]:
            raise PatchError("nothing to undo")
        txn = journal["undo"][-1]
        result = self._restore(txn, "undo", force)
        journal["undo"].pop()
        journal["redo"].append(txn)
        self._save_journal(journal)
        result.update({"undo_depth": len(journal["undo"]),
                       "redo_depth": len(journal["redo"])})
        return result

    def redo(self, force: bool = False) -> dict:
        journal = self._load_journal()
        if not journal["redo"]:
            raise PatchError("nothing to redo")
        txn = journal["redo"][-1]
        result = self._restore(txn, "redo", force)
        journal["redo"].pop()
        journal["undo"].append(txn)
        self._save_journal(journal)
        result.update({"undo_depth": len(journal["undo"]),
                       "redo_depth": len(journal["redo"])})
        return result

    def history(self) -> dict:
        journal = self._load_journal()
        def brief(txn):
            return {"seq": txn["seq"], "id": txn["id"], "label": txn["label"],
                    "at": txn["at"],
                    "files": [f["path"] for f in txn["files"]]}
        return {"undo": [brief(t) for t in journal["undo"]],
                "redo": [brief(t) for t in journal["redo"]]}
