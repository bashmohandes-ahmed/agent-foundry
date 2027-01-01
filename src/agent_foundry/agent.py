# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""The agent loop: plan -> act through policy -> verify -> evidence.

Differentiators baked into the loop itself:
- Budgets: hard caps on steps and tokens; hitting one stops cleanly.
- Verification gate: `finish` is rejected until a verify command has
  passed after the last write (or the operator waives it explicitly).
- Evidence bundle: diff, test output, token ledger, and the hash of
  the event chain are returned together — claims ship with receipts.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .context import pack
from .events import EventLog
from .executor import run_command
from .indexer import index_workspace, rank_files
from .memory import (DEFAULT_MAX_ITEMS, DEFAULT_MAX_TOKENS,
                     MemoryError, MemoryStore, default_store)
from .plugins import PluginError, PluginRegistry, default_registry
from .policy import Decision, Policy
from .routing import CostBudgetExceeded, RoutingError
from .test_intel import (discover_stacks, run_test_plan,
                         select_affected)
from .workspace import Workspace, WorkspaceError
from .worktrees import WorktreeError, WorktreeManager


@dataclass
class Budget:
    max_steps: int = 40
    max_tokens: int = 200_000
    spent_tokens: int = 0

    def charge(self, tokens: int) -> bool:
        self.spent_tokens += tokens
        return self.spent_tokens <= self.max_tokens


@dataclass
class Result:
    status: str
    summary: str
    steps: int
    tokens: int
    evidence: dict = field(default_factory=dict)


class Agent:
    def __init__(self, workspace: Path, provider, policy: Policy | None = None,
                 budget: Budget | None = None, verify_command: str | None = None,
                 session_dir: Path | None = None,
                 task_worktree: dict | None = None,
                 role: str | None = None,
                 memory=True, memory_path: Path | None = None,
                 memory_max_items: int = DEFAULT_MAX_ITEMS,
                 memory_max_tokens: int = DEFAULT_MAX_TOKENS,
                 plugins=True):
        self.ws = Workspace(workspace)
        self.provider = provider
        self.policy = policy or Policy(mode="approve")
        self.budget = budget or Budget()
        self.verify_command = verify_command
        session_dir = session_dir or (self.ws.root / ".foundry")
        self.log = EventLog(Path(session_dir) / "session.jsonl")
        self._dirty_since_verify = False
        self._test_reports: list[dict] = []
        # Day 4 isolation: when the agent runs in a task worktree, its
        # identity (branch/base) rides in the evidence bundle. Fall back
        # to the metadata the worktree manager left in .foundry/.
        self.task_worktree = task_worktree
        if self.task_worktree is None:
            meta = self.ws.root / ".foundry" / "task.json"
            if meta.is_file():
                try:
                    self.task_worktree = json.loads(meta.read_text())
                except (OSError, json.JSONDecodeError):
                    self.task_worktree = None
        self._verified = verify_command is None
        # Day 5: role identity tags every event; only a reviewer
        # phase may end with a submit_review verdict (enforced by
        # RolePolicy before dispatch, re-checked here).
        self.role = role
        self.review_submission: dict | None = None
        # Day 7 persistent memory: on by default, repo-local (the
        # main repo when running in a task worktree, so it survives
        # worktree removal). Pass memory=False to disable, or a
        # MemoryStore to share one across team phases.
        if isinstance(memory, MemoryStore):
            self.memory: MemoryStore | None = memory
        elif memory:
            self.memory = (MemoryStore(Path(memory_path),
                                       root=self.ws.root)
                           if memory_path else
                           default_store(self.ws.root,
                                         self.task_worktree))
        else:
            self.memory = None
        self.memory_max_items = memory_max_items
        self.memory_max_tokens = memory_max_tokens
        self._memory_retrieved: list[dict] = []
        self._memory_stored: list[str] = []
        self._current_task = ""
        self._first_error: str | None = None
        # Day 8 browser/tool plugins: on by default (the policy
        # network gate still decides every call), pass False to
        # remove the tools entirely, or a PluginRegistry to share
        # one across team phases / inject fixtures.
        if isinstance(plugins, PluginRegistry):
            self.plugins: PluginRegistry | None = plugins
        elif plugins:
            self.plugins = default_registry()
        else:
            self.plugins = None
        self._plugin_calls: list[dict] = []
        base_policy = getattr(self.policy, "base", self.policy)
        if hasattr(base_policy, "plugin_tools"):
            base_policy.plugin_tools = (
                set(self.plugins.tools()) if self.plugins else set())

    # -- tool dispatch -------------------------------------------------
    def _dispatch(self, tool: str, args: dict) -> dict:
        ws = self.ws
        if tool == "list_files":
            return {"files": ws.list_files(args.get("pattern", "**/*"))}
        if tool == "read_file":
            return {"content": ws.read_file(args["path"], args.get("start", 1),
                                            args.get("end"))}
        if tool == "search":
            return {"hits": ws.search(args["query"])}
        if tool == "index":
            idx = index_workspace(ws)
            return {"file_count": idx["file_count"], "languages": idx["languages"],
                    "symbol_count": idx["symbol_count"]}
        if tool == "write_file":
            self._dirty_since_verify = True
            return ws.write_file(args["path"], args["content"])
        if tool == "patch_file":
            self._dirty_since_verify = True
            return ws.patch_file(args["path"], args["old"], args["new"],
                                 allow_fuzzy=bool(args.get("allow_fuzzy", True)))
        if tool == "apply_patch":
            self._dirty_since_verify = True
            return ws.apply_patch(args["ops"], label=str(args.get("label", "")))
        if tool in {"undo_patch", "redo_patch"}:
            self._dirty_since_verify = True
            fn = ws.undo_patch if tool == "undo_patch" else ws.redo_patch
            return fn(force=bool(args.get("force", False)))
        if tool == "patch_history":
            return ws.patch_history()
        if tool == "discover_tests":
            return {"plans": [p.to_dict()
                              for p in discover_stacks(ws.root)]}
        if tool == "affected_tests":
            return select_affected(ws.root,
                                   [str(c) for c in args.get("changed") or []])
        if tool == "run_tests":
            # Fast feedback only: an affected-only (or even full-suite)
            # run here never satisfies the verification gate, which
            # still requires the operator's verify command. A flaky
            # result is recorded as flaky, never as verified.
            report = run_test_plan(
                ws.root,
                changed=[str(c) for c in args["changed"]]
                if args.get("changed") is not None else None,
                full=bool(args.get("full", False)),
                repeats=int(args.get("repeats", 1)),
                timeout=int(args.get("timeout", 300)))
            summary = {
                "command": report["command"],
                "selected_count": report["selection"]["selected_count"],
                "all_tests_count": report["selection"]["all_tests_count"],
                "targeted": report["selection"]["targeted"],
                "escalate_full": report["selection"]["escalate_full"],
                "status": report["assessment"]["status"],
                "flaky_tests": report["assessment"]["flaky_tests"],
                "counts_as_verified":
                    report["assessment"]["counts_as_verified"],
                "exit_codes": report["assessment"]["exit_codes"],
            }
            self._test_reports.append(summary)
            return {**summary,
                    "selected": report["selection"]["selected"],
                    "output_tail": report["runs"][-1]["output_tail"]
                    if report["runs"] else ""}
        if tool == "run_command":
            result = run_command(args["command"], ws.root,
                                 timeout=int(args.get("timeout", 120)))
            if self.verify_command and args["command"] == self.verify_command:
                self._verified = result["exit_code"] == 0
                if self._verified:
                    self._dirty_since_verify = False
            return result
        if tool == "worktree_status":
            if not self.task_worktree:
                raise WorkspaceError(
                    "not running in a task worktree (no .foundry/task.json)")
            try:
                mgr = WorktreeManager(Path(self.task_worktree["repo"]))
                review = mgr.diff(self.task_worktree["id"])
            except (WorktreeError, KeyError) as exc:
                raise WorkspaceError(str(exc)) from exc
            return {k: review[k] for k in
                    ("id", "branch", "base_ref", "commits_ahead", "files",
                     "insertions", "deletions", "dirty_files")}
        if tool == "submit_review":
            if self.role != "reviewer":
                raise WorkspaceError(
                    "submit_review belongs to the reviewer role only")
            from .roles import RoleError, parse_review
            try:
                self.review_submission = parse_review(args)
            except RoleError as exc:
                raise WorkspaceError(str(exc)) from exc
            return {"recorded": True,
                    "verdict": self.review_submission["verdict"]}
        if tool == "recall_memory":
            if self.memory is None:
                raise WorkspaceError("persistent memory is disabled")
            try:
                hits = self.memory.search(
                    str(args.get("query") or self._current_task),
                    max_items=self.memory_max_items,
                    max_tokens=self.memory_max_tokens)
            except MemoryError as exc:
                raise WorkspaceError(str(exc)) from exc
            return {"memory": [
                        {k: h[k] for k in
                         ("id", "kind", "text", "tags", "files",
                          "score", "reasons", "stale_files")}
                        for h in hits],
                    "note": "stored hints from earlier runs; verify "
                            "against the current code before relying"}
        if tool == "remember":
            if self.memory is None:
                raise WorkspaceError("persistent memory is disabled")
            try:
                result = self.memory.add(
                    str(args.get("kind", "fact")),
                    str(args.get("text", "")),
                    tags=args.get("tags") or [],
                    files=args.get("files") or [],
                    key=args.get("key"),
                    source=f"agent:{self.role or 'agent'}")
            except MemoryError as exc:
                raise WorkspaceError(str(exc)) from exc
            self._memory_stored.append(result["entry"]["id"])
            return {"stored": result["entry"]["id"],
                    "created": result["created"],
                    "reinforced": result["reinforced"],
                    "superseded": result["superseded"]}
        if self.plugins is not None and tool in self.plugins.tools():
            owner = self.plugins.owner(tool)
            target = str(args.get("url") or args.get("query")
                         or "")[:160]
            try:
                result = self.plugins.call(tool, args)
            except PluginError as exc:
                self._plugin_calls.append(
                    {"plugin": owner, "tool": tool, "target": target,
                     "ok": False, "error": str(exc)[:240]})
                self.log.append("plugin_call", {
                    "role": self.role, "plugin": owner, "tool": tool,
                    "target": target, "ok": False,
                    "error": str(exc)[:240]})
                raise WorkspaceError(str(exc)) from exc
            detail = {}
            for key in ("status", "bytes", "result_count",
                        "redirects", "redactions", "truncated"):
                if key in result:
                    detail[key] = result[key]
            self._plugin_calls.append(
                {"plugin": owner, "tool": tool, "target": target,
                 "ok": True, **detail})
            self.log.append("plugin_call", {
                "role": self.role, "plugin": owner, "tool": tool,
                "target": target, "ok": True, **detail})
            return result
        if tool == "git_status":
            return {"status": ws.git("status", "--short")}
        if tool == "git_diff":
            return {"diff": ws.git("diff")[:12000]}
        raise WorkspaceError(f"unknown tool {tool}")

    # -- main loop ------------------------------------------------------
    def run(self, task: str) -> Result:
        self._current_task = task
        idx = index_workspace(self.ws)
        self.log.append("task_started", {
            "task": task, "role": self.role,
            "provider": getattr(self.provider, "name", "?"),
            "mode": self.policy.mode, "relevant_files": rank_files(idx, task)})
        history: list[dict] = [{"task": task, "relevant": rank_files(idx, task)}]
        if self.memory is not None:
            try:
                hits = self.memory.search(
                    task, max_items=self.memory_max_items,
                    max_tokens=self.memory_max_tokens)
            except (MemoryError, OSError) as exc:
                hits = []
                self.log.append("memory_error",
                                {"role": self.role, "error": str(exc)})
            if hits:
                self._memory_retrieved = [
                    {"id": h["id"], "kind": h["kind"],
                     "score": h["score"]} for h in hits]
                history.append({
                    "memory": [
                        {k: h[k] for k in
                         ("id", "kind", "text", "tags", "files",
                          "score", "stale_files")} for h in hits],
                    "memory_note": "stored facts/decisions/lessons "
                                   "from earlier runs on this repo; "
                                   "hints to verify against the "
                                   "current code, not proof"})
                self.log.append("memory_retrieved", {
                    "role": self.role,
                    "entries": self._memory_retrieved,
                    "store_entries": self.memory.stats()["active"]})
        status, summary, step = "budget_exhausted", "step budget reached", 0

        for step in range(1, self.budget.max_steps + 1):
            packed = pack(task, rank_files(idx, task), history)
            try:
                reply = self.provider.next(task, packed["history"])
            except RoutingError as exc:
                # Cost cap / strong-model failure: stop cleanly with
                # the reason in the chain, never crash or downgrade.
                status = ("cost_budget_exhausted"
                          if isinstance(exc, CostBudgetExceeded)
                          else "provider_error")
                summary = str(exc)
                self.log.append(status, {"role": self.role,
                                         "error": summary})
                break
            drain = getattr(self.provider, "drain_events", None)
            if callable(drain):
                for entry in drain():
                    self.log.append("model_call", entry)
            if not self.budget.charge(reply.input_tokens + reply.output_tokens):
                status, summary = "budget_exhausted", "token budget reached"
                self.log.append("budget_exhausted", {"tokens": self.budget.spent_tokens})
                break
            action = reply.action
            tool, args = action.get("tool", ""), action.get("args", {}) or {}
            self.log.append("action_proposed", {
                "step": step, "tool": tool, "role": self.role,
                "thought": str(action.get("thought", ""))[:500],
                "tokens": reply.input_tokens + reply.output_tokens,
                "model": reply.model, "tier": reply.tier,
                "route_reason": reply.route_reason,
                "cost_micro_usd": reply.cost_micro_usd})

            if tool == "finish":
                if self._dirty_since_verify or not self._verified:
                    obs = {"error": "verification gate: run the verify command "
                                    f"({self.verify_command!r}) successfully after "
                                    "your last write before finishing"}
                    self.log.append("finish_rejected", obs)
                    history.append({"observation": obs})
                    continue
                status, summary = "done", str(args.get("summary", ""))
                self.log.append("task_finished", {"summary": summary})
                break

            verdict = self.policy.classify(tool, args)
            self.log.append("policy_verdict", {
                "step": step, "tool": tool, "decision": verdict.decision.value,
                "risk": verdict.risk.value, "reason": verdict.reason})
            if verdict.decision is not Decision.ALLOW:
                if self.plugins is not None \
                        and tool in self.plugins.tools():
                    self.log.append("plugin_denied", {
                        "step": step, "role": self.role,
                        "plugin": self.plugins.owner(tool),
                        "tool": tool,
                        "decision": verdict.decision.value,
                        "risk": verdict.risk.value,
                        "reason": verdict.reason})
                    self._plugin_calls.append({
                        "plugin": self.plugins.owner(tool),
                        "tool": tool,
                        "target": str(args.get("url")
                                      or args.get("query")
                                      or "")[:160],
                        "ok": False,
                        "denied": verdict.reason})
                obs = {"denied": verdict.reason, "risk": verdict.risk.value}
                history.append({"tool": tool, "observation": obs})
                continue
            try:
                obs = self._dispatch(tool, args)
            except (WorkspaceError, KeyError, OSError) as exc:
                obs = {"error": str(exc)}
                if self._first_error is None:
                    self._first_error = f"{tool}: {exc}"[:240]
            self.log.append("observation", {
                "step": step, "tool": tool,
                "result": json.loads(json.dumps(obs, default=str)[:6000]
                                     if len(json.dumps(obs, default=str)) > 6000
                                     else json.dumps(obs, default=str))})
            history.append({"tool": tool, "observation": obs})
            if tool == "submit_review" and self.review_submission:
                status = "done"
                summary = (f"review "
                           f"{self.review_submission['verdict']}: "
                           f"{self.review_submission['summary']}")
                self.log.append("review_submitted", {
                    "role": self.role, **self.review_submission})
                break

        # Day 7: the engine records the outcome (coder / solo agent
        # only; planner and reviewer phases do not journal). A
        # verified finish becomes a fact, any other end a lesson.
        if self.memory is not None and self.role in (None, "coder"):
            changed = []
            for line in self.ws.git("status", "--short").splitlines():
                # Porcelain v1: XY<space>path. Anything else (e.g.
                # "(not a git repository)") is not a changed file.
                if len(line) < 4 or line[2] != " " or \
                        not set(line[:2]) <= set(" MADRCU?!"):
                    continue
                name = line[3:].strip().strip('"')
                if " -> " in name:
                    name = name.split(" -> ")[-1]
                if name:
                    changed.append(name)
            recorded = self.memory.record_outcome(
                task, status, summary,
                verify_command=self.verify_command,
                changed_files=changed, role=self.role,
                first_error=self._first_error)
            if recorded:
                self._memory_stored.append(recorded["entry"]["id"])
                self.log.append("memory_stored", {
                    "role": self.role,
                    "id": recorded["entry"]["id"],
                    "kind": recorded["entry"]["kind"],
                    "created": recorded["created"],
                    "reinforced": recorded["reinforced"]})
        evidence = {
            "git_status": self.ws.git("status", "--short"),
            "git_diff": self.ws.git("diff")[:12000],
            "verified": self._verified and not self._dirty_since_verify,
            "verify_command": self.verify_command,
            "tokens": self.budget.spent_tokens,
            "session": self.log.summary(),
            "chain": self.log.verify()[1],
            "test_intelligence": self._test_reports[-1]
            if self._test_reports else None,
            "role": self.role,
            "cost_ledger": (self.provider.ledger.summary()
                            if getattr(self.provider, "ledger", None)
                            is not None else None),
            "review": self.review_submission,
            "memory": ({"enabled": True,
                        "store": str(self.memory.path),
                        "retrieved": self._memory_retrieved,
                        "stored": list(self._memory_stored),
                        "active_entries":
                            self.memory.stats()["active"],
                        "recovered_from_corrupt":
                            self.memory.recovered_from_corrupt}
                       if self.memory is not None else
                       {"enabled": False, "retrieved": [],
                        "stored": []}),
            "plugins": {
                "enabled": self.plugins is not None,
                "tools": (list(self.plugins.tools())
                          if self.plugins else []),
                "network": getattr(
                    getattr(self.policy, "base", self.policy),
                    "network", None),
                "calls": list(self._plugin_calls)},
            "worktree": ({k: self.task_worktree.get(k) for k in
                          ("id", "branch", "path", "base_ref", "base_commit")}
                         if self.task_worktree else None),
        }
        return Result(status=status, summary=summary, steps=step,
                      tokens=self.budget.spent_tokens, evidence=evidence)
