# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Workspace tools: safe paths, atomic patches, search, git evidence."""
from __future__ import annotations

import difflib
import re
import subprocess
from pathlib import Path

from .patches import PatchEngine, PatchError

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".foundry"}
MAX_READ = 200_000


class WorkspaceError(Exception):
    pass


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise WorkspaceError(f"workspace {root} is not a directory")
        self.patches = PatchEngine(self.root, self.resolve)

    def resolve(self, rel: str) -> Path:
        target = (self.root / rel).resolve()
        if target != self.root and self.root not in target.parents:
            raise WorkspaceError(f"path escapes workspace: {rel}")
        return target

    def list_files(self, pattern: str = "**/*", limit: int = 500) -> list[str]:
        out = []
        for p in sorted(self.root.glob(pattern)):
            if any(part in SKIP_DIRS for part in p.relative_to(self.root).parts):
                continue
            if p.is_file():
                out.append(str(p.relative_to(self.root)))
            if len(out) >= limit:
                break
        return out

    def read_file(self, rel: str, start: int = 1, end: int | None = None) -> str:
        p = self.resolve(rel)
        if not p.is_file():
            raise WorkspaceError(f"no such file: {rel}")
        data = p.read_bytes()[:MAX_READ]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceError(f"binary file: {rel}") from exc
        lines = text.splitlines()
        end = end or len(lines)
        return "\n".join(f"{i:5d} {lines[i-1]}" for i in range(start, min(end, len(lines)) + 1))

    def write_file(self, rel: str, content: str) -> dict:
        """Create/overwrite one file as an undoable transaction."""
        result = self.apply_patch(
            [{"path": rel, "action": "write", "new": content}],
            label=f"write {rel}")
        return {"path": rel, "diff": result["diff"],
                "transaction": result["transaction"]}

    def patch_file(self, rel: str, old: str, new: str,
                   allow_fuzzy: bool = True) -> dict:
        """Patch one file as an undoable transaction. Exact unique anchor
        first; a unique whitespace/similarity recovery may apply (see
        patches.py). Ambiguous or missing anchors fail loudly and leave
        the file untouched."""
        result = self.apply_patch(
            [{"path": rel, "old": old, "new": new,
              "allow_fuzzy": allow_fuzzy}], label=f"patch {rel}")
        return {"path": rel, "diff": result["diff"],
                "anchor": result["anchors"][rel][0],
                "transaction": result["transaction"]}

    def apply_patch(self, ops, label: str = "") -> dict:
        """Atomic multi-file patch transaction (patch/create/delete/write
        operations). Either every operation lands or none does."""
        try:
            return self.patches.apply(ops, label=label)
        except PatchError as exc:
            raise WorkspaceError(str(exc)) from exc

    def undo_patch(self, force: bool = False) -> dict:
        """Restore the last transaction byte-exactly. Refuses to clobber
        files changed since, unless force=True."""
        try:
            return self.patches.undo(force=force)
        except PatchError as exc:
            raise WorkspaceError(str(exc)) from exc

    def redo_patch(self, force: bool = False) -> dict:
        try:
            return self.patches.redo(force=force)
        except PatchError as exc:
            raise WorkspaceError(str(exc)) from exc

    def patch_history(self) -> dict:
        try:
            return self.patches.history()
        except PatchError as exc:
            raise WorkspaceError(str(exc)) from exc

    def search(self, query: str, limit: int = 50) -> list[dict]:
        try:
            rx = re.compile(query)
        except re.error:
            rx = re.compile(re.escape(query))
        hits = []
        for rel in self.list_files(limit=5000):
            try:
                text = self.resolve(rel).read_text(encoding="utf-8", errors="strict")
            except (UnicodeDecodeError, WorkspaceError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": rel, "line": n, "text": line.strip()[:200]})
                    if len(hits) >= limit:
                        return hits
        return hits

    def git(self, *args: str) -> str:
        probe = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                               cwd=self.root, capture_output=True, text=True)
        if probe.returncode != 0:
            return "(not a git repository)"
        proc = subprocess.run(["git", *args], cwd=self.root, capture_output=True,
                              text=True, timeout=30)
        return (proc.stdout + proc.stderr).strip()


def _diff(path: str, before: str, after: str) -> str:
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{path}", tofile=f"b/{path}"))[:8000]
