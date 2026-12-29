# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Git worktree isolation: one task, one worktree, one branch.

Parallel agent tasks in a single checkout collide: they share the
index, the working tree and HEAD, so one task's half-finished patch
is another task's starting point. Day 4 gives every task its own
linked worktree on its own ``foundry/<slug>`` branch, created from a
pinned base commit. The main checkout is never touched by a task,
two tasks editing the same file cannot see each other, and review is
a diff against the pinned base — committed and uncommitted work
together, untracked files included.

Safety rules, enforced here rather than by convention:

- Branch names and task ids are derived from a sanitised slug;
  caller-supplied refs are verified with ``rev-parse`` and may not
  look like options. Nothing reaches git as a shell string.
- Creation is serialised with a lock file in the git common dir, so
  parallel creators cannot claim the same id/branch/path.
- The registry lives in the git common dir (shared by every linked
  worktree), is written atomically, and is reconciled against
  ``git worktree list`` — a deleted directory reports as ``missing``,
  never as healthy.
- ``commit`` refuses secret-like paths (same pattern as the policy
  engine) and never stages ``.foundry/`` session state.
- ``remove`` refuses a dirty worktree, and refuses to delete a
  branch with unmerged commits, unless forced explicitly.
- A PR summary states verification only when the caller supplies
  it; this module never invents a passing test run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .policy import SECRET_PATHS

BRANCH_PREFIX = "foundry/"
MAX_SLUG = 48
REGISTRY_NAME = "foundry-worktrees.json"
LOCK_NAME = "foundry-worktrees.lock"


class WorktreeError(Exception):
    pass


def slugify(task: str) -> str:
    """Deterministic, git-safe slug from a task title ('' if none)."""
    slug = re.sub(r"[^a-z0-9]+", "-", task.lower()).strip("-")
    slug = slug[:MAX_SLUG].strip("-")
    if slug:
        return slug
    # Non-Latin titles (e.g. Arabic) still need a stable, unique-ish id.
    digest = hashlib.sha256(task.strip().encode("utf-8")).hexdigest()[:10]
    return f"task-{digest}" if task.strip() else ""


@dataclass
class TaskWorktree:
    id: str
    task: str
    branch: str
    path: str
    base_ref: str
    base_commit: str
    created_at: str
    status: str = "active"          # active | missing | removed
    repo: str = ""                  # main checkout the task branched from
    base_dirty: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class _Lock:
    """Cross-process lock via O_EXCL file creation in the common dir."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path, self.timeout, self.fd = path, timeout, None

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                if time.monotonic() > deadline:
                    raise WorktreeError(
                        f"worktree registry is locked ({self.path}); "
                        "another creator is running or a stale lock remains")
                time.sleep(0.02)

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.path.unlink(missing_ok=True)
        return False


class WorktreeManager:
    def __init__(self, repo: Path, worktrees_root: Path | None = None):
        self.repo = Path(repo).resolve()
        if not self.repo.is_dir():
            raise WorktreeError(f"not a directory: {repo}")
        top = self._git("rev-parse", "--show-toplevel", check=False)
        if top.returncode != 0:
            raise WorktreeError(f"not a git repository: {repo}")
        self.toplevel = Path(top.stdout.strip()).resolve()
        common = self._git("rev-parse", "--git-common-dir").stdout.strip()
        self.common_dir = (self.toplevel / common).resolve() \
            if not Path(common).is_absolute() else Path(common)
        self.registry_path = self.common_dir / REGISTRY_NAME
        self.worktrees_root = Path(worktrees_root).resolve() if worktrees_root \
            else self.toplevel.parent / f"{self.toplevel.name}.foundry-worktrees"

    # -- git plumbing --------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None,
             check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(["git", *args], cwd=cwd or getattr(self, "toplevel", self.repo),
                              capture_output=True, text=True, timeout=120)
        if check and proc.returncode != 0:
            raise WorktreeError(
                f"git {' '.join(args[:3])} failed: "
                f"{(proc.stderr or proc.stdout).strip()[:400]}")
        return proc

    def _resolve_commit(self, ref: str) -> str:
        if not ref or ref.startswith("-") or any(c in ref for c in " \t\n"):
            raise WorktreeError(f"invalid base ref: {ref!r}")
        proc = self._git("rev-parse", "--verify", f"{ref}^{{commit}}",
                         check=False)
        if proc.returncode != 0:
            raise WorktreeError(f"base ref does not resolve to a commit: {ref!r} "
                                "(an empty repository has no HEAD to branch from)")
        return proc.stdout.strip()

    def _branch_exists(self, branch: str) -> bool:
        return self._git("show-ref", "--verify", "--quiet",
                         f"refs/heads/{branch}", check=False).returncode == 0

    def _dirty_files(self, cwd: Path) -> list[str]:
        out = self._git("status", "--porcelain", cwd=cwd).stdout
        return [line[3:] for line in out.splitlines() if line.strip()]

    # -- registry ------------------------------------------------------
    def _load_registry(self) -> list[dict]:
        if not self.registry_path.is_file():
            return []
        try:
            data = json.loads(self.registry_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise WorktreeError(f"corrupt worktree registry: {exc}") from exc
        if not isinstance(data, list):
            raise WorktreeError("corrupt worktree registry: not a list")
        return data

    def _save_registry(self, entries: list[dict]) -> None:
        tmp = self.registry_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, indent=2))
        os.replace(tmp, self.registry_path)

    def _lock(self) -> _Lock:
        return _Lock(self.common_dir / LOCK_NAME)

    # -- create / list / get -------------------------------------------
    def create(self, task: str, base_ref: str = "HEAD",
               task_id: str | None = None) -> TaskWorktree:
        slug = slugify(task_id or task)
        if not slug:
            raise WorktreeError("task title produces an empty slug; "
                                "give a task or an explicit task_id")
        base_commit = self._resolve_commit(base_ref)
        base_dirty = self._dirty_files(self.toplevel)
        with self._lock():
            entries = self._load_registry()
            taken_ids = {e["id"] for e in entries if e.get("status") != "removed"}
            ident, n = slug, 2
            while (ident in taken_ids or self._branch_exists(BRANCH_PREFIX + ident)
                   or (self.worktrees_root / ident).exists()):
                ident = f"{slug}-{n}"
                n += 1
            branch = BRANCH_PREFIX + ident
            path = self.worktrees_root / ident
            path.parent.mkdir(parents=True, exist_ok=True)
            proc = self._git("worktree", "add", "-b", branch, str(path),
                             base_commit, check=False)
            if proc.returncode != 0:
                # Clean any partial registration so a retry starts fresh.
                self._git("worktree", "prune", check=False)
                raise WorktreeError(
                    f"git worktree add failed: "
                    f"{(proc.stderr or proc.stdout).strip()[:400]}")
            entry = TaskWorktree(
                id=ident, task=task, branch=branch, path=str(path),
                base_ref=base_ref, base_commit=base_commit,
                created_at=datetime.now(timezone.utc).isoformat(),
                base_dirty=base_dirty,
                repo=str(self.toplevel))
            entries.append(entry.to_dict())
            self._save_registry(entries)
        # Session metadata inside the worktree (never committed: commit()
        # excludes .foundry/ and diff review filters it out).
        meta_dir = path / ".foundry"
        meta_dir.mkdir(exist_ok=True)
        (meta_dir / "task.json").write_text(json.dumps(entry.to_dict(), indent=2))
        return entry

    def _live_paths(self) -> dict[str, str]:
        """path -> branch for every worktree git knows about."""
        out = self._git("worktree", "list", "--porcelain").stdout
        live, current = {}, None
        for line in out.splitlines():
            if line.startswith("worktree "):
                current = line[len("worktree "):].strip()
                live[current] = ""
            elif line.startswith("branch ") and current:
                live[current] = line[len("branch "):].strip() \
                    .removeprefix("refs/heads/")
        return live

    def list(self, include_removed: bool = False) -> list[dict]:
        live = self._live_paths()
        result = []
        for entry in self._load_registry():
            entry = dict(entry)
            if entry.get("status") == "removed":
                if include_removed:
                    result.append(entry)
                continue
            if entry["path"] not in live or not Path(entry["path"]).is_dir():
                entry["status"] = "missing"
            else:
                entry["status"] = "active"
                entry["live_branch"] = live.get(entry["path"], "")
                entry["dirty_files"] = [f for f in self._dirty_files(Path(entry["path"]))
                                        if not f.startswith(".foundry/")]
            result.append(entry)
        return result

    def get(self, ident: str) -> TaskWorktree:
        for entry in self.list(include_removed=True):
            if ident in (entry["id"], entry["branch"]):
                if entry["status"] == "removed":
                    raise WorktreeError(f"worktree {ident!r} was removed")
                return TaskWorktree(**{k: entry[k] for k in
                                       TaskWorktree.__dataclass_fields__})
        raise WorktreeError(f"unknown task worktree: {ident!r} "
                            "(see `foundry worktree list`)")

    # -- diff review ---------------------------------------------------
    def diff(self, ident: str, max_chars: int = 60_000) -> dict:
        wt = self.get(ident)
        path = Path(wt.path)
        if wt.status == "missing" or not path.is_dir():
            raise WorktreeError(f"worktree directory is missing: {wt.path}")
        numstat = self._git("diff", "--numstat", wt.base_commit,
                            cwd=path).stdout
        files = []
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) == 3 and not parts[2].startswith(".foundry/"):
                files.append({"path": parts[2],
                              "insertions": None if parts[0] == "-" else int(parts[0]),
                              "deletions": None if parts[1] == "-" else int(parts[1]),
                              "untracked": False})
        untracked = [f for f in self._git(
            "ls-files", "--others", "--exclude-standard", cwd=path
        ).stdout.splitlines() if f and not f.startswith(".foundry/")]
        for rel in untracked:
            try:
                lines = len((path / rel).read_bytes().splitlines())
            except OSError:
                lines = None
            files.append({"path": rel, "insertions": lines,
                          "deletions": 0, "untracked": True})
        unified = self._git("diff", wt.base_commit, "--", ".",
                            ":(exclude).foundry", cwd=path).stdout
        for rel in untracked:
            proc = subprocess.run(
                ["git", "diff", "--no-index", "--", "/dev/null", rel],
                cwd=path, capture_output=True, text=True, timeout=60)
            unified += proc.stdout  # exit 1 simply means "differences found"
        truncated = len(unified) > max_chars
        commits = self._git("log", "--format=%h %s",
                            f"{wt.base_commit}..HEAD", cwd=path).stdout.splitlines()
        return {
            "id": wt.id, "branch": wt.branch, "path": wt.path,
            "base_ref": wt.base_ref, "base_commit": wt.base_commit,
            "head_commit": self._resolve_commit_at(path, "HEAD"),
            "commits_ahead": commits,
            "files": files,
            "insertions": sum(f["insertions"] or 0 for f in files),
            "deletions": sum(f["deletions"] or 0 for f in files),
            "dirty_files": [f for f in self._dirty_files(path)
                            if not f.startswith(".foundry/")],
            "diff": unified[:max_chars], "diff_truncated": truncated,
        }

    def _resolve_commit_at(self, cwd: Path, ref: str) -> str:
        return self._git("rev-parse", "--verify", f"{ref}^{{commit}}",
                         cwd=cwd).stdout.strip()

    def _merge_check(self, wt: TaskWorktree) -> dict:
        """Would the committed branch merge into the current base ref?
        Uncommitted work is not part of a merge, and the result says so."""
        base_now = self._resolve_commit(wt.base_ref) \
            if wt.base_ref != "HEAD" else wt.base_commit
        proc = self._git("merge-tree", "--write-tree", "--name-only",
                         base_now, wt.branch, check=False)
        conflicted = []
        if proc.returncode != 0:
            lines = proc.stdout.splitlines()
            # --name-only: tree oid, conflicted files, blank, messages
            if len(lines) > 1:
                for line in lines[1:]:
                    if not line.strip():
                        break
                    conflicted.append(line.strip())
        return {"against": wt.base_ref, "against_commit": base_now,
                "clean": proc.returncode == 0,
                "conflicted_files": conflicted,
                "note": "committed branch only; uncommitted files are "
                        "not merged until committed"}

    # -- PR-ready summary ------------------------------------------------
    def summary(self, ident: str, verification: str | None = None) -> dict:
        wt = self.get(ident)
        review = self.diff(ident)
        title = wt.task.strip().splitlines()[0][:120] if wt.task.strip() else wt.id
        file_lines = "\n".join(
            f"- `{f['path']}` (+{f['insertions'] if f['insertions'] is not None else '?'}"
            f" / -{f['deletions'] if f['deletions'] is not None else '?'})"
            + (" (untracked)" if f["untracked"] else "")
            for f in review["files"]) or "- (no changes)"
        commit_lines = "\n".join(f"- {c}" for c in review["commits_ahead"]) \
            or "- (none yet — changes are uncommitted)"
        merge = self._merge_check(wt)
        body = (
            f"## Summary\n\n{wt.task.strip()}\n\n"
            f"## Changes\n\n{file_lines}\n\n"
            f"Total: +{review['insertions']} / -{review['deletions']} "
            f"across {len(review['files'])} file(s), based on "
            f"`{wt.base_ref}` ({wt.base_commit[:12]}).\n\n"
            f"## Commits\n\n{commit_lines}\n\n"
            f"## Verification\n\n"
            + (verification if verification else
               "Not recorded. Run the project's verify command in the "
               "task worktree before merging — this summary does not "
               "claim a passing run.")
            + f"\n\n## Merge check\n\n"
            + (f"Branch merges cleanly into `{merge['against']}` "
               f"({merge['against_commit'][:12]}), committed work only."
               if merge["clean"] else
               f"Conflicts against `{merge['against']}` in: "
               + ", ".join(merge["conflicted_files"] or ["(see git merge-tree)"]))
            + "\n")
        return {"id": wt.id, "branch": wt.branch, "path": wt.path,
                "title": title, "body_markdown": body,
                "files": review["files"],
                "insertions": review["insertions"],
                "deletions": review["deletions"],
                "commits_ahead": review["commits_ahead"],
                "dirty_files": review["dirty_files"],
                "merge_check": merge,
                "verification": verification}

    # -- commit / remove / prune -----------------------------------------
    def commit(self, ident: str, message: str) -> dict:
        wt = self.get(ident)
        path = Path(wt.path)
        if not message.strip():
            raise WorktreeError("commit message is empty")
        self._git("add", "-A", "--", ".", ":(exclude).foundry", cwd=path)
        staged = [f for f in self._git("diff", "--cached", "--name-only",
                                       cwd=path).stdout.splitlines() if f]
        secrets = [f for f in staged if SECRET_PATHS.search(f)]
        if secrets:
            self._git("reset", "--quiet", cwd=path, check=False)
            raise WorktreeError(
                "refusing to commit secret-like path(s): "
                + ", ".join(secrets) + " (unstaged again; nothing committed)")
        if not staged:
            raise WorktreeError("nothing to commit: worktree matches HEAD")
        proc = self._git("commit", "-m", message, cwd=path, check=False)
        if proc.returncode != 0:
            raise WorktreeError(
                f"git commit failed: {(proc.stderr or proc.stdout).strip()[:400]}"
                " (is user.name/user.email configured?)")
        return {"id": wt.id, "branch": wt.branch,
                "commit": self._resolve_commit_at(path, "HEAD"),
                "files": staged, "message": message}

    def remove(self, ident: str, force: bool = False,
               delete_branch: bool = False) -> dict:
        wt = self.get(ident)
        path = Path(wt.path)
        if path.is_dir():
            dirty = [f for f in self._dirty_files(path)
                     if not f.startswith(".foundry/")]
            if dirty and not force:
                raise WorktreeError(
                    f"worktree {wt.id} has uncommitted changes "
                    f"({', '.join(dirty[:5])}); commit them or use force")
            # Our own session metadata must not block removal; every
            # other dirty file was already checked above.
            meta = path / ".foundry"
            if meta.is_dir():
                import shutil
                shutil.rmtree(meta, ignore_errors=True)
            args = ["worktree", "remove"] + (["--force"] if force else []) \
                + [str(path)]
            proc = self._git(*args, check=False)
            if proc.returncode != 0 and not force:
                raise WorktreeError(
                    f"git worktree remove failed: "
                    f"{(proc.stderr or proc.stdout).strip()[:400]}")
        self._git("worktree", "prune", check=False)
        branch_deleted = False
        if delete_branch and self._branch_exists(wt.branch):
            proc = self._git("branch", "-D" if force else "-d", wt.branch,
                             check=False)
            if proc.returncode != 0:
                raise WorktreeError(
                    f"worktree removed but branch {wt.branch} kept: "
                    f"{(proc.stderr or proc.stdout).strip()[:300]} "
                    "(unmerged commits; force deletes them)")
            branch_deleted = True
        with self._lock():
            entries = self._load_registry()
            for entry in entries:
                if entry["id"] == wt.id:
                    entry["status"] = "removed"
            self._save_registry(entries)
        return {"id": wt.id, "branch": wt.branch, "removed": True,
                "branch_deleted": branch_deleted}

    def prune(self) -> dict:
        self._git("worktree", "prune")
        entries = self.list(include_removed=True)
        return {"known": len(entries),
                "active": sum(1 for e in entries if e["status"] == "active"),
                "missing": [e["id"] for e in entries if e["status"] == "missing"],
                "removed": sum(1 for e in entries if e["status"] == "removed")}
