# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Policy engine: every tool call is classified before it runs.

Modes:
  observe  — read-only; writes and commands are denied.
  approve  — risky actions need a human callback to say yes.
  auto     — allowed within the workspace and command allowlist.

Network (Day 8) is a separate axis, because a web fetch is
read-only yet can exfiltrate through its query/URL: plugin tools
(web_search / fetch_url) and network shell commands are gated by
``network`` = off | ask | allow (default ask — a human approves
each call, even in auto mode; allow = operator pre-approved
research traffic; off = nothing leaves the machine). Observe
mode still permits network research under that gate, so a
read-only planner can read docs without gaining write access.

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
                 approver: Callable[[str, Risk, str], bool] | None = None,
                 network: str = "ask",
                 plugin_tools: set[str] | None = None):
        if mode not in {"observe", "approve", "auto"}:
            raise ValueError(f"unknown mode {mode!r}")
        if network not in {"off", "ask", "allow"}:
            raise ValueError(f"unknown network setting {network!r}")
        self.mode = mode
        self.allowlist = allowlist if allowlist is not None else set(DEFAULT_ALLOWLIST)
        self.approver = approver
        self.network = network
        # Tools provided by plugins (Day 8); the agent syncs this
        # from its registry so a disabled plugin's tools are
        # unknown here and denied like any unknown tool.
        from .plugins import PLUGIN_TOOLS
        self.plugin_tools = (set(plugin_tools)
                             if plugin_tools is not None
                             else set(PLUGIN_TOOLS))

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
        if tool in self.plugin_tools:
            return self._classify_plugin(tool, args)
        if tool == "run_command":
            cmd = str(args.get("command", "")).strip()
            if DESTRUCTIVE.search(cmd):
                return Verdict(Decision.DENY, Risk.DESTRUCTIVE, "destructive command pattern")
            if NETWORK.search(cmd):
                if self.network == "off":
                    return Verdict(Decision.DENY, Risk.NETWORK,
                                   "network is off: "
                                   f"{cmd[:80]}")
                if self.network == "allow":
                    return self._gate(Risk.NETWORK,
                                      f"network command: {cmd[:80]}")
                return self._gate(Risk.NETWORK, f"network command: {cmd[:80]}", hard_ask=True)
            program = cmd.split()[0].split("/")[-1] if cmd else ""
            if program not in self.allowlist:
                return Verdict(Decision.DENY, Risk.EXEC,
                               f"{program!r} not in command allowlist")
            return self._gate(Risk.EXEC, f"run: {cmd[:80]}")
        return Verdict(Decision.DENY, Risk.EXEC, f"unknown tool {tool!r}")

    def _classify_plugin(self, tool: str, args: dict) -> Verdict:
        """Plugin tools: validate args statically, then the network
        gate. Validation runs even when network is off, so a bad
        proposal is refused for the real reason."""
        from .memory import contains_secret
        from .plugins import (MAX_LIMIT, MAX_MAX_CHARS, MAX_QUERY_CHARS,
                              MAX_TIMEOUT, static_url_problem)
        if tool == "web_search":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip() \
                    or len(query) > MAX_QUERY_CHARS:
                return Verdict(Decision.DENY, Risk.NETWORK,
                               f"web_search query must be "
                               f"1..{MAX_QUERY_CHARS} chars")
            limit = args.get("limit", 5)
            if not isinstance(limit, int) \
                    or not 1 <= limit <= MAX_LIMIT:
                return Verdict(Decision.DENY, Risk.NETWORK,
                               f"web_search limit must be an "
                               f"integer 1..{MAX_LIMIT}")
            if contains_secret(query):
                return Verdict(Decision.DENY, Risk.NETWORK,
                               "secret-like content in query is "
                               "never sent (value not echoed)")
            what = f"web_search: {query.strip()[:80]}"
        elif tool == "fetch_url":
            problem = static_url_problem(str(args.get("url", "")))
            if problem:
                return Verdict(Decision.DENY, Risk.NETWORK, problem)
            max_chars = args.get("max_chars", 8000)
            if not isinstance(max_chars, int) \
                    or not 200 <= max_chars <= MAX_MAX_CHARS:
                return Verdict(Decision.DENY, Risk.NETWORK,
                               f"fetch_url max_chars must be an "
                               f"integer 200..{MAX_MAX_CHARS}")
            timeout = args.get("timeout", 15)
            if not isinstance(timeout, int) \
                    or not 1 <= timeout <= MAX_TIMEOUT:
                return Verdict(Decision.DENY, Risk.NETWORK,
                               f"fetch_url timeout must be an "
                               f"integer 1..{MAX_TIMEOUT}")
            what = f"fetch_url: {str(args.get('url', ''))[:120]}"
        else:
            import json as _json
            try:
                size = len(_json.dumps(args, default=str))
            except (TypeError, ValueError):
                return Verdict(Decision.DENY, Risk.NETWORK,
                               f"{tool} args are not JSON-serialisable")
            if size > 4000:
                return Verdict(Decision.DENY, Risk.NETWORK,
                               f"{tool} args too large (>4000 chars)")
            if contains_secret(_json.dumps(args, default=str)):
                return Verdict(Decision.DENY, Risk.NETWORK,
                               "secret-like content in plugin args "
                               "is never sent (value not echoed)")
            what = f"plugin tool {tool}"
        return self._network_gate(what)

    def _network_gate(self, what: str) -> Verdict:
        if self.network == "off":
            return Verdict(Decision.DENY, Risk.NETWORK,
                           f"network is off: {what}")
        if self.network == "allow":
            return Verdict(Decision.ALLOW, Risk.NETWORK,
                           f"network allowed by operator: {what}")
        if self.approver is not None:
            ok = self.approver(what, Risk.NETWORK, self.mode)
            return Verdict(Decision.ALLOW if ok else Decision.DENY,
                           Risk.NETWORK,
                           f"{'approved' if ok else 'rejected'} "
                           f"by human: {what}")
        return Verdict(Decision.ASK, Risk.NETWORK,
                       f"needs approval: {what}")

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
