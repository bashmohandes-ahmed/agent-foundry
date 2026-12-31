# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Policy engine: every tool call is classified before it runs.

Modes:
  observe  — read-only; writes and commands are denied.
  approve  — risky actions need a human callback to say yes.
  auto     — allowed within the workspace and command allowlist.

Hard denials (secrets, escaping the workspace, destructive shell) apply
in every mode. The agent can never talk its way past this layer because
classification happens outside the model.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Callable


class Risk(Enum):
    READ = "read"
    WRITE = "write"
    EXEC = "exec"
    NETWORK = "network"
    DESTRUCTIVE = "destructive"


class Decision(Enum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass
class Verdict:
    decision: Decision
    risk: Risk
    reason: str


SECRET_PATHS = re.compile(
    r"(^|/)(\.env(\..*)?|id_rsa.*|.*\.pem|.*\.key|credentials.*|.*secret.*)$", re.I)
DESTRUCTIVE = re.compile(
    r"\b(rm\s+-rf|mkfs|dd\s+if=|shutdown|reboot|git\s+push\s+.*--force|"
    r"git\s+reset\s+--hard|chmod\s+-R\s+777|curl[^|]*\|\s*(sh|bash))\b")
NETWORK = re.compile(r"\b(curl|wget|ssh|scp|nc|telnet|ftp)\b")
DEFAULT_ALLOWLIST = {
    "python3", "python", "pytest", "ruff", "git", "ls", "cat", "grep",
    "find", "head", "tail", "wc", "go", "node", "npm", "cargo", "make",
}


class Policy:
    def __init__(self, mode: str = "approve",
                 allowlist: set[str] | None = None,
                 approver: Callable[[str, Risk, str], bool] | None = None):
        if mode not in {"observe", "approve", "auto"}:
            raise ValueError(f"unknown mode {mode!r}")
        self.mode = mode
        self.allowlist = allowlist if allowlist is not None else set(DEFAULT_ALLOWLIST)
        self.approver = approver

    def classify(self, tool: str, args: dict) -> Verdict:
        if tool in {"read_file", "list_files", "search", "index", "git_status",
                    "git_diff", "patch_history", "discover_tests",
                    "affected_tests", "worktree_status",
                    "recall_memory"}:
            path = str(args.get("path", ""))
            for changed in args.get("changed") or []:
                changed = str(changed)
                if SECRET_PATHS.search(changed) or changed.startswith("/") \
                        or ".." in changed.split("/"):
                    return Verdict(Decision.DENY, Risk.READ,
                                   f"bad changed path: {changed}")
            if SECRET_PATHS.search(path):
                return Verdict(Decision.DENY, Risk.READ, "secret-like path is never read")
            return Verdict(Decision.ALLOW, Risk.READ, "read-only")
        if tool == "remember":
            from .memory import KINDS, contains_secret
            if args.get("kind", "fact") not in KINDS:
                return Verdict(Decision.DENY, Risk.WRITE,
                               "remember kind must be fact, decision "
                               "or lesson")
            if contains_secret(str(args.get("text", ""))):
                return Verdict(Decision.DENY, Risk.WRITE,
                               "secret-like content is never stored "
                               "in memory (value not echoed)")
            return self._gate(Risk.WRITE,
                              f"remember {args.get('kind', 'fact')}")
        if tool in {"undo_patch", "redo_patch"}:
            what = tool.replace("_", " ")
            if args.get("force"):
                what += " (force: may overwrite later edits)"
            return self._gate(Risk.WRITE, what)
        if tool in {"write_file", "patch_file", "apply_patch"}:
            if tool == "apply_patch":
                ops = args.get("ops")
                if not isinstance(ops, list) or not ops:
                    return Verdict(Decision.DENY, Risk.WRITE,
                                   "apply_patch needs a non-empty ops list")
                paths = [str(o.get("path", "")) if isinstance(o, dict) else ""
                         for o in ops]
            else:
                paths = [str(args.get("path", ""))]
            for path in paths:
                if not path:
                    return Verdict(Decision.DENY, Risk.WRITE, "missing path")
                if SECRET_PATHS.search(path):
                    return Verdict(Decision.DENY, Risk.WRITE,
                                   f"secret-like path is never written: {path}")
                if path.startswith("/") or ".." in path.split("/"):
                    return Verdict(Decision.DENY, Risk.WRITE,
                                   f"path escapes workspace: {path}")
            label = ", ".join(paths) if len(paths) <= 4 else f"{len(paths)} files"
            return self._gate(Risk.WRITE, f"{tool} {label}")
        if tool == "run_tests":
            repeats = args.get("repeats", 1)
            if not isinstance(repeats, int) or not 1 <= repeats <= 10:
                return Verdict(Decision.DENY, Risk.EXEC,
                               "run_tests repeats must be an integer 1..10")
            for changed in args.get("changed") or []:
                changed = str(changed)
                if SECRET_PATHS.search(changed) or changed.startswith("/") \
                        or ".." in changed.split("/"):
                    return Verdict(Decision.DENY, Risk.EXEC,
                                   f"bad changed path: {changed}")
            scope = "full suite" if args.get("full") else \
                f"affected tests for {len(args.get('changed') or [])} changed file(s)"
            return self._gate(Risk.EXEC,
                              f"run_tests: {scope}, repeats={repeats}")
        if tool == "run_command":
            cmd = str(args.get("command", "")).strip()
            if DESTRUCTIVE.search(cmd):
                return Verdict(Decision.DENY, Risk.DESTRUCTIVE, "destructive command pattern")
            if NETWORK.search(cmd):
                return self._gate(Risk.NETWORK, f"network command: {cmd[:80]}", hard_ask=True)
            program = cmd.split()[0].split("/")[-1] if cmd else ""
            if program not in self.allowlist:
                return Verdict(Decision.DENY, Risk.EXEC,
                               f"{program!r} not in command allowlist")
            return self._gate(Risk.EXEC, f"run: {cmd[:80]}")
        return Verdict(Decision.DENY, Risk.EXEC, f"unknown tool {tool!r}")

    def _gate(self, risk: Risk, what: str, hard_ask: bool = False) -> Verdict:
        if self.mode == "observe":
            return Verdict(Decision.DENY, risk, f"observe mode: {what}")
        if self.mode == "auto" and not hard_ask:
            return Verdict(Decision.ALLOW, risk, what)
        if self.approver is not None:
            ok = self.approver(what, risk, self.mode)
            return Verdict(Decision.ALLOW if ok else Decision.DENY, risk,
                           f"{'approved' if ok else 'rejected'} by human: {what}")
        return Verdict(Decision.ASK, risk, f"needs approval: {what}")
