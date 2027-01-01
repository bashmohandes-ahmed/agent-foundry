# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Multi-agent roles: planner / coder / reviewer, separated by engine.

Day 5 replaces "one model does everything and grades its own work"
with three roles whose separation is enforced outside the model:

- **Planner** is read-only. It inspects the repo and must finish with
  a structured plan (steps, files in scope, acceptance criteria,
  risks). It cannot write, execute, or approve anything.
- **Coder** is the only role that may write or execute, under the
  operator's policy mode and the verification gate. It receives the
  plan as its contract.
- **Reviewer** is read-only and cannot patch what it reviews. It
  receives the task, the plan, and the measured diff (snapshot vs
  snapshot, not the coder's prose) and must submit a structured
  verdict via `submit_review`. A blocking verdict sends the findings
  back to the coder for a bounded number of revision rounds; if the
  reviewer still blocks, the run ends `blocked_by_reviewer` — a
  passing test suite alone never overrides the reviewer.

Each role has its own step/token budget (cumulative across revision
rounds) and its own policy: planner and reviewer are forced to
observe mode even when the operator runs the coder in auto mode.
Tool allowlists are checked before the base policy, so a role can
never talk its way into a tool it does not own — `submit_review`
belongs to the reviewer alone, writes belong to the coder alone.

The engine adds deterministic guardrail findings the model cannot
waive: secret-like content in added lines, a deleted test file,
changes outside the planner's declared scope, no change at all, or
an unverified coder result. A model "approve" with a blocking
guardrail finding is recorded as a block, with the source named.

All phases append to one hash-chained session log, every event
tagged with its role, so the whole team run replays as one audit
trail. The evidence bundle carries the plan, every review round,
the per-role budget ledger, and the final measured diff.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .agent import Agent, Budget
from .events import EventLog
from .memory import (DEFAULT_MAX_ITEMS, DEFAULT_MAX_TOKENS,
                     MemoryError, MemoryStore, default_store)
from .policy import Decision, Policy, Risk, Verdict
from .workspace import SKIP_DIRS

READ_TOOLS = (
    "list_files", "read_file", "search", "index", "git_status",
    "git_diff", "patch_history", "discover_tests", "affected_tests",
    "worktree_status", "recall_memory",
    # Day 8: research tools, read-only but network-gated by policy
    # (off/ask/allow) — every role may look docs up, none may
    # bypass the gate.
    "web_search", "fetch_url",
)
NETWORK_TOOLS = ("web_search", "fetch_url")
WRITE_TOOLS = ("write_file", "patch_file", "apply_patch",
               "undo_patch", "redo_patch", "remember")
EXEC_TOOLS = ("run_command", "run_tests")

MAX_SNAPSHOT_BYTES = 1_000_000
MAX_DIFF_CHARS = 24_000

# Secret-like *content* in added lines (paths are already refused by
# policy). Deliberately narrow: an assignment of a long literal to a
# credential-named variable, or a well-known token shape.
_SECRET_CONTENT = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|passwd|access[_-]?token|"
    r"private[_-]?key)\b\s*[:=]\s*['\"][^'\"]{8,}['\"]"
    r"|\bsk-[A-Za-z0-9]{20,}\b"
    r"|\bghp_[A-Za-z0-9]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")
_TEST_FILE = re.compile(
    r"(^|/)(test_[^/]+|[^/]+_test|[^/]+\.test|[^/]+\.spec)\."
    r"(py|js|ts|tsx|jsx|go|rb|php|java|cs)$|(^|/)tests?/")


@dataclass(frozen=True)
class RoleSpec:
    name: str
    purpose: str
    tools: tuple[str, ...]
    policy_mode: str            # "observe" (forced) or "inherit"
    default_steps: int
    default_tokens: int
    instructions: str

    def to_dict(self) -> dict:
        return {"name": self.name, "purpose": self.purpose,
                "tools": list(self.tools),
                "policy_mode": self.policy_mode,
                "default_budget": {"max_steps": self.default_steps,
                                   "max_tokens": self.default_tokens}}


PLANNER = RoleSpec(
    name="planner",
    purpose="Inspect the repo read-only and produce the plan the "
            "coder must follow.",
    tools=READ_TOOLS,
    policy_mode="observe",
    default_steps=12,
    default_tokens=40_000,
    instructions=(
        "You are the PLANNER. You are read-only: you cannot write "
        "files or run commands, and trying wastes your budget. "
        "Inspect what you need, then finish with summary = a JSON "
        "object: {\"steps\": [\"...\"], \"files\": [\"path/in/scope\"], "
        "\"acceptance\": [\"observable criterion\"], "
        "\"risks\": [\"...\"]}. List every file the coder may need "
        "to change in \"files\" — changes outside that scope will "
        "be blocked at review. Do not claim you changed anything."),
)
CODER = RoleSpec(
    name="coder",
    purpose="Implement the plan; the only role that may write or "
            "execute, under the verification gate.",
    tools=READ_TOOLS + WRITE_TOOLS + EXEC_TOOLS,
    policy_mode="inherit",
    default_steps=40,
    default_tokens=200_000,
    instructions=(
        "You are the CODER. Implement the planner's plan exactly; "
        "stay inside its file scope. If the reviewer sends "
        "findings, fix every blocking finding and nothing else. "
        "Run the verify command after your last write; finish is "
        "rejected until it passes. You cannot approve your own "
        "work — submit_review is not your tool."),
)
REVIEWER = RoleSpec(
    name="reviewer",
    purpose="Judge the measured diff against the task and plan; "
            "approve or block with findings. Cannot write.",
    tools=READ_TOOLS + ("submit_review",),
    policy_mode="observe",
    default_steps=12,
    default_tokens=60_000,
    instructions=(
        "You are the REVIEWER. You are read-only: you cannot fix "
        "the code yourself. Judge the diff you are given against "
        "the task, the plan's scope and acceptance criteria. "
        "Block on: wrong or incomplete behaviour, weakened or "
        "deleted tests, hardcoded answers to test inputs, secrets, "
        "out-of-scope changes, unverified claims. End by calling "
        "submit_review with {\"verdict\": \"approve\"|\"block\", "
        "\"summary\": \"...\", \"findings\": [{\"severity\": "
        "\"blocking\"|\"warning\"|\"info\", \"file\": \"path\", "
        "\"message\": \"what is wrong and what would fix it\"}]}. "
        "A block needs at least one finding; an approve with a "
        "blocking finding is recorded as a block."),
)

DEFAULT_ROLES: dict[str, RoleSpec] = {r.name: r
                                      for r in (PLANNER, CODER, REVIEWER)}


def role_system_prompt(spec: RoleSpec) -> str:
    from .providers import SYSTEM
    return SYSTEM + "\n\n" + spec.instructions


class RolePolicy:
    """Tool allowlist per role, checked before the base policy.

    Planner/reviewer base policies are forced to observe mode by
    the orchestrator; this wrapper additionally guarantees a role
    only ever reaches tools it owns, whatever the base mode is.
    """

    def __init__(self, spec: RoleSpec, base: Policy):
        self.spec = spec
        self.base = base
        self.mode = base.mode

    def classify(self, tool: str, args: dict) -> Verdict:
        if tool == "submit_review":
            if self.spec.name != "reviewer":
                return Verdict(
                    Decision.DENY, Risk.READ,
                    f"role {self.spec.name} may not submit_review; "
                    "only the reviewer approves or blocks")
            return Verdict(Decision.ALLOW, Risk.READ,
                           "reviewer verdict submission")
        if tool not in self.spec.tools:
            risk = (Risk.WRITE if tool in WRITE_TOOLS else
                    Risk.EXEC if tool in EXEC_TOOLS else Risk.READ)
            return Verdict(
                Decision.DENY, risk,
                f"role {self.spec.name} may not use {tool} "
                f"(allowed: {', '.join(self.spec.tools)})")
        return self.base.classify(tool, args)


# ------------------------------------------------------------ parsing

class RoleError(ValueError):
    pass


def _loads_maybe(text: str):
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    start = text.find("{")
    if start < 0:
        return None
    try:
        return json.loads(text[start:])
    except json.JSONDecodeError:
        return None


def _str_list(value, field_name: str, cap: int = 50) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or \
            not all(isinstance(v, str) for v in value):
        raise RoleError(f"plan field {field_name!r} must be a list "
                        "of strings")
    return [v.strip() for v in value if v.strip()][:cap]


def parse_plan(summary: str) -> dict:
    """Planner finish summary -> validated plan dict.

    A JSON plan is validated field by field. Plain prose is kept as
    a one-step plan with no declared scope (scope guardrail then
    cannot fire — stated in the plan, never silently assumed)."""
    data = _loads_maybe(summary)
    if not isinstance(data, dict):
        text = (summary or "").strip()
        if not text:
            raise RoleError("planner finished with an empty plan")
        return {"steps": [text[:2000]], "files": [], "acceptance": [],
                "risks": [], "structured": False}
    steps = _str_list(data.get("steps"), "steps")
    if not steps:
        raise RoleError("plan needs at least one step")
    files = _str_list(data.get("files"), "files")
    for path in files:
        if path.startswith("/") or ".." in path.split("/"):
            raise RoleError(f"plan file escapes workspace: {path}")
    return {"steps": steps, "files": files,
            "acceptance": _str_list(data.get("acceptance"), "acceptance"),
            "risks": _str_list(data.get("risks"), "risks"),
            "structured": True}


SEVERITIES = ("blocking", "warning", "info")


def parse_review(args: dict) -> dict:
    """submit_review args -> validated verdict dict.

    Engine rules: verdict is approve|block; a block needs >= 1
    finding; any blocking finding forces the verdict to block even
    if the model said approve (recorded, with `coerced` flagged)."""
    if not isinstance(args, dict):
        raise RoleError("submit_review args must be an object")
    verdict = str(args.get("verdict", "")).strip().lower()
    if verdict not in {"approve", "block"}:
        raise RoleError("submit_review verdict must be 'approve' or "
                        f"'block', got {verdict!r}")
    raw = args.get("findings") or []
    if not isinstance(raw, list):
        raise RoleError("submit_review findings must be a list")
    findings = []
    for item in raw[:50]:
        if not isinstance(item, dict):
            raise RoleError("each finding must be an object")
        severity = str(item.get("severity", "blocking")).lower()
        if severity not in SEVERITIES:
            raise RoleError(f"finding severity must be one of "
                            f"{SEVERITIES}, got {severity!r}")
        message = str(item.get("message", "")).strip()
        if not message:
            raise RoleError("each finding needs a message")
        findings.append({"severity": severity,
                         "file": str(item.get("file", "")).strip(),
                         "message": message[:1000],
                         "source": "reviewer"})
    if verdict == "block" and not findings:
        raise RoleError("a blocking verdict needs at least one "
                        "finding saying what is wrong")
    coerced = verdict == "approve" and any(
        f["severity"] == "blocking" for f in findings)
    if coerced:
        verdict = "block"
    return {"verdict": verdict,
            "summary": str(args.get("summary", "")).strip()[:2000],
            "findings": findings, "coerced": coerced}


# ------------------------------------------------------- diff snapshot

def snapshot(root: Path) -> dict[str, str]:
    """Text-file contents keyed by relative path (bounded, sorted).

    The reviewer's diff is measured from snapshots, so it covers
    non-git workspaces and untracked files alike, and never depends
    on the coder's own description of what it did."""
    root = Path(root)
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        try:
            if path.stat().st_size > MAX_SNAPSHOT_BYTES:
                out[str(rel)] = (f"<{path.stat().st_size} bytes, "
                                 "too large to snapshot>")
                continue
            out[str(rel)] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            out[str(rel)] = f"<binary sha256:{digest[:16]}>"
    return out


def diff_snapshots(before: dict[str, str],
                   after: dict[str, str]) -> dict:
    changed, chunks = [], []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        kind = ("created" if old is None else
                "deleted" if new is None else "modified")
        changed.append({"path": path, "kind": kind})
        chunks.append("".join(difflib.unified_diff(
            (old or "").splitlines(keepends=True),
            (new or "").splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}")))
    diff = "".join(chunks)
    return {"changed_files": changed,
            "diff": diff[:MAX_DIFF_CHARS],
            "diff_truncated": len(diff) > MAX_DIFF_CHARS}


def guardrail_findings(plan: dict, measured: dict,
                       coder_evidence: dict) -> list[dict]:
    """Deterministic blocking findings the reviewer cannot waive."""
    findings = []

    def block(file: str, message: str) -> None:
        findings.append({"severity": "blocking", "file": file,
                         "message": message, "source": "engine"})

    changed = measured["changed_files"]
    if not changed:
        block("", "coder finished but the measured diff is empty; "
                  "nothing was changed")
    scope = set(plan.get("files") or [])
    for entry in changed:
        path = entry["path"]
        if scope and path not in scope:
            block(path, "changed outside the planner's declared "
                        f"scope {sorted(scope)}")
        if entry["kind"] == "deleted" and _TEST_FILE.search(path):
            block(path, "test file deleted; removing tests is not "
                        "a fix")
    for line in measured["diff"].splitlines():
        if line.startswith("+") and not line.startswith("+++") \
                and _SECRET_CONTENT.search(line):
            block("", "secret-like content in an added line "
                      "(value redacted from this finding)")
            break
    if coder_evidence.get("verify_command") and \
            not coder_evidence.get("verified"):
        block("", "coder result is not verified: the verify "
                  "command did not pass after the last write")
    return findings


# --------------------------------------------------------- orchestrator

@dataclass
class TeamResult:
    status: str
    summary: str
    plan: dict | None = None
    reviews: list[dict] = field(default_factory=list)
    rounds: int = 0
    ledger: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"status": self.status, "summary": self.summary,
                "plan": self.plan, "reviews": self.reviews,
                "rounds": self.rounds, "ledger": self.ledger,
                "evidence": self.evidence}


class Team:
    """Planner -> coder -> reviewer with bounded revision rounds.

    `providers` maps role name -> provider instance (kept across
    rounds, so a scripted mock continues its script) or a factory
    callable(role_name) -> provider for a fresh one per phase.
    `budgets` maps role name -> Budget; defaults come from the
    role specs. Budgets are cumulative across rounds: revision
    rounds spend from the same coder/reviewer allowances.
    """

    def __init__(self, workspace: Path, providers: dict,
                 operator_policy: Policy | None = None,
                 budgets: dict[str, Budget] | None = None,
                 verify_command: str | None = None,
                 max_revisions: int = 2,
                 session_dir: Path | None = None,
                 task_worktree: dict | None = None,
                 cost_ledger=None, memory=True,
                 memory_max_items: int = DEFAULT_MAX_ITEMS,
                 memory_max_tokens: int = DEFAULT_MAX_TOKENS,
                 plugins=True):
        if max_revisions < 0:
            raise RoleError("max_revisions must be >= 0")
        missing = [r for r in DEFAULT_ROLES if r not in providers]
        if missing:
            raise RoleError(f"missing provider(s) for role(s): "
                            f"{', '.join(missing)}")
        self.root = Path(workspace)
        self.providers = providers
        self.operator_policy = operator_policy or Policy(mode="approve")
        self.verify_command = verify_command
        self.max_revisions = max_revisions
        self.session_dir = session_dir or (self.root / ".foundry")
        self.task_worktree = task_worktree
        self.budgets = {}
        for name, spec in DEFAULT_ROLES.items():
            self.budgets[name] = (budgets or {}).get(name) or Budget(
                max_steps=spec.default_steps,
                max_tokens=spec.default_tokens)
        self._spent_steps = {name: 0 for name in DEFAULT_ROLES}
        # Day 6: one shared cost ledger across roles. Explicit, or
        # discovered from routed providers (they must agree on one).
        if cost_ledger is None:
            found = {id(getattr(pr, "ledger", None)): pr.ledger
                     for pr in providers.values()
                     if getattr(pr, "ledger", None) is not None}
            if len(found) > 1:
                raise RoleError(
                    "routed providers carry different cost ledgers; "
                    "pass one shared cost_ledger")
            cost_ledger = next(iter(found.values()), None)
        self.cost_ledger = cost_ledger
        # Day 7: one shared repo memory across phases — the planner
        # recalls, the coder may remember, the reviewer recalls.
        if isinstance(memory, MemoryStore):
            self.memory: MemoryStore | None = memory
        elif memory:
            self.memory = default_store(self.root, task_worktree)
        else:
            self.memory = None
        self.memory_max_items = memory_max_items
        self.memory_max_tokens = memory_max_tokens
        self._memory_retrieved: list[dict] = []
        self._memory_stored: list[str] = []
        # Day 8: one shared plugin registry across phases.
        from .plugins import PluginRegistry, default_registry
        if isinstance(plugins, PluginRegistry):
            self.plugins = plugins
        elif plugins:
            self.plugins = default_registry()
        else:
            self.plugins = None
        self._plugin_calls: list[dict] = []

    # -- plumbing ------------------------------------------------------
    def _provider(self, role: str):
        provider = self.providers[role]
        return provider(role) if callable(provider) and \
            not hasattr(provider, "next") else provider

    def _policy(self, spec: RoleSpec) -> RolePolicy:
        if spec.policy_mode == "observe":
            # Observe forces read-only locally, but the operator's
            # network setting + approver carry over: a planner may
            # read docs through the network gate, never around it.
            base = Policy(
                mode="observe",
                allowlist=self.operator_policy.allowlist,
                approver=self.operator_policy.approver,
                network=getattr(self.operator_policy, "network",
                                "ask"),
                plugin_tools=set(self.operator_policy.plugin_tools))
        else:
            base = self.operator_policy
        return RolePolicy(spec, base)

    def _phase(self, spec: RoleSpec, task: str,
               verify: bool = False):
        budget = self.budgets[spec.name]
        remaining = budget.max_steps - self._spent_steps[spec.name]
        phase_budget = Budget(
            max_steps=max(0, remaining),
            max_tokens=budget.max_tokens,
            spent_tokens=budget.spent_tokens)
        agent = Agent(self.root, self._provider(spec.name),
                      policy=self._policy(spec), budget=phase_budget,
                      verify_command=self.verify_command if verify
                      else None,
                      session_dir=self.session_dir,
                      task_worktree=self.task_worktree,
                      role=spec.name,
                      memory=self.memory if self.memory else False,
                      memory_max_items=self.memory_max_items,
                      memory_max_tokens=self.memory_max_tokens,
                      plugins=self.plugins if self.plugins
                      else False)
        result = agent.run(task)
        self._memory_retrieved += agent._memory_retrieved
        self._memory_stored += agent._memory_stored
        self._plugin_calls += agent._plugin_calls
        self._spent_steps[spec.name] += result.steps
        budget.spent_tokens = phase_budget.spent_tokens
        return agent, result

    def _ledger(self) -> dict:
        by_role = (self.cost_ledger.summary()["by_role"]
                   if self.cost_ledger is not None else {})
        out = {}
        for name in DEFAULT_ROLES:
            cost = by_role.get(name, {})
            out[name] = {
                "steps": self._spent_steps[name],
                "max_steps": self.budgets[name].max_steps,
                "tokens": self.budgets[name].spent_tokens,
                "max_tokens": self.budgets[name].max_tokens,
                "policy_mode":
                    self._policy(DEFAULT_ROLES[name]).mode,
                "model_calls": cost.get("calls", 0),
                "discarded_calls": cost.get("discarded_calls", 0),
                "unpriced_calls": cost.get("unpriced_calls", 0),
                "known_cost_micro_usd":
                    cost.get("known_cost_micro_usd", 0),
                "known_cost_usd": cost.get("known_cost_usd",
                                           "$0.000000")}
        return out

    def _log(self, kind: str, payload: dict) -> None:
        EventLog(Path(self.session_dir) / "session.jsonl").append(
            kind, payload)

    # -- main flow -------------------------------------------------------
    def run(self, task: str) -> TeamResult:
        before = snapshot(self.root)
        self._log("team_started", {
            "task": task, "max_revisions": self.max_revisions,
            "roles": {n: s.to_dict() for n, s in DEFAULT_ROLES.items()},
            "budgets": {n: {"max_steps": b.max_steps,
                            "max_tokens": b.max_tokens}
                        for n, b in self.budgets.items()}})

        # 1. Planner (read-only, own budget).
        _, planned = self._phase(
            PLANNER,
            f"Task: {task}\n\nPlan this task. Inspect the repo "
            "read-only, then finish with the JSON plan described "
            "in your instructions.")
        if planned.status != "done":
            return self._finish(
                "planner_failed",
                f"planner did not produce a plan ({planned.status}: "
                f"{planned.summary}); coder never ran",
                plan=None, reviews=[], rounds=0, before=before)
        try:
            plan = parse_plan(planned.summary)
        except RoleError as exc:
            return self._finish(
                "planner_failed",
                f"planner plan rejected: {exc}; coder never ran",
                plan=None, reviews=[], rounds=0, before=before)
        self._log("plan_accepted", {"role": "planner", "plan": plan})

        reviews: list[dict] = []
        findings: list[dict] = []
        coder_summary = ""
        coder_evidence: dict = {}
        for round_no in range(1, self.max_revisions + 2):
            # 2. Coder (only writer; verification gate applies).
            coder_task = (
                f"Task: {task}\n\nPlanner's plan (your contract):\n"
                f"{json.dumps(plan, indent=2)}")
            if findings:
                coder_task += (
                    "\n\nThe reviewer BLOCKED your previous attempt. "
                    "Fix every blocking finding, change nothing "
                    "else, and re-verify:\n"
                    + json.dumps(findings, indent=2))
            _, coded = self._phase(CODER, coder_task, verify=True)
            coder_summary, coder_evidence = coded.summary, coded.evidence
            if coded.status != "done":
                return self._finish(
                    "coder_failed",
                    f"coder round {round_no} ended {coded.status}: "
                    f"{coded.summary}; reviewer approval is not "
                    "possible without a verified coder result",
                    plan=plan, reviews=reviews, rounds=round_no,
                    before=before, coder_summary=coder_summary,
                    coder_evidence=coder_evidence)

            # 3. Reviewer (read-only) judges the measured diff.
            measured = diff_snapshots(before, snapshot(self.root))
            engine_findings = guardrail_findings(
                plan, measured, coder_evidence)
            review_task = (
                f"Task: {task}\n\nPlan:\n{json.dumps(plan, indent=2)}"
                f"\n\nCoder summary (claim, not evidence): "
                f"{coder_summary}\nVerified by engine: "
                f"{coder_evidence.get('verified')}\n"
                f"Changed files: "
                f"{json.dumps(measured['changed_files'])}\n"
                f"Measured diff"
                f"{' (truncated)' if measured['diff_truncated'] else ''}"
                f":\n{measured['diff'] or '(empty)'}\n\n"
                "Inspect files read-only if needed, then call "
                "submit_review exactly once.")
            reviewer_agent, reviewed = self._phase(REVIEWER, review_task)
            submission = reviewer_agent.review_submission
            if submission is None:
                reviews.append({
                    "round": round_no, "verdict": "inconclusive",
                    "summary": reviewed.summary,
                    "findings": engine_findings,
                    "reviewer_status": reviewed.status})
                return self._finish(
                    "reviewer_inconclusive",
                    f"reviewer round {round_no} submitted no verdict "
                    f"({reviewed.status}); an unreviewed patch is "
                    "never reported as done",
                    plan=plan, reviews=reviews, rounds=round_no,
                    before=before, coder_summary=coder_summary,
                    coder_evidence=coder_evidence)
            all_findings = submission["findings"] + engine_findings
            verdict = submission["verdict"]
            if verdict == "approve" and any(
                    f["severity"] == "blocking"
                    for f in engine_findings):
                verdict = "block"
            record = {"round": round_no, "verdict": verdict,
                      "model_verdict": submission["verdict"],
                      "coerced": submission["coerced"],
                      "summary": submission["summary"],
                      "findings": all_findings}
            reviews.append(record)
            self._log("review_verdict", {"role": "reviewer", **record})
            if verdict == "approve":
                return self._finish(
                    "done",
                    f"reviewer approved round {round_no}: "
                    f"{submission['summary'] or coder_summary}",
                    plan=plan, reviews=reviews, rounds=round_no,
                    before=before, coder_summary=coder_summary,
                    coder_evidence=coder_evidence)
            findings = [f for f in all_findings
                        if f["severity"] == "blocking"]
            if round_no > self.max_revisions:
                return self._finish(
                    "blocked_by_reviewer",
                    f"reviewer blocked after {round_no} round(s) "
                    f"({len(findings)} blocking finding(s)); the "
                    "patch is NOT done, whatever the tests say",
                    plan=plan, reviews=reviews, rounds=round_no,
                    before=before, coder_summary=coder_summary,
                    coder_evidence=coder_evidence)
        raise AssertionError("unreachable: revision loop is bounded")

    def _finish(self, status: str, summary: str, *, plan, reviews,
                rounds: int, before: dict, coder_summary: str = "",
                coder_evidence: dict | None = None) -> TeamResult:
        measured = diff_snapshots(before, snapshot(self.root))
        # Day 7: a reviewer block becomes failure lessons, so the
        # next run on this repo starts knowing what was rejected.
        if self.memory is not None and status == "blocked_by_reviewer":
            for review in reviews:
                for finding in review.get("findings") or []:
                    if finding.get("severity") != "blocking":
                        continue
                    try:
                        stored = self.memory.add(
                            "lesson",
                            "Reviewer blocked: "
                            f"{finding.get('message', '')} "
                            f"(task: {summary[:160]})",
                            tags=["reviewer-block"],
                            files=([finding["file"]]
                                   if finding.get("file") else []),
                            source="reviewer")
                        self._memory_stored.append(
                            stored["entry"]["id"])
                    except MemoryError:
                        pass    # memory never fails a team run
        log = EventLog(Path(self.session_dir) / "session.jsonl")
        evidence = {
            "changed_files": measured["changed_files"],
            "diff": measured["diff"],
            "diff_truncated": measured["diff_truncated"],
            "verified": bool((coder_evidence or {}).get("verified")),
            "verify_command": self.verify_command,
            "coder_summary": coder_summary,
            "cost_ledger": (self.cost_ledger.summary()
                            if self.cost_ledger is not None else None),
            "memory": ({"enabled": True,
                        "store": str(self.memory.path),
                        "retrieved": self._memory_retrieved,
                        "stored": list(self._memory_stored),
                        "active_entries":
                            self.memory.stats()["active"]}
                       if self.memory is not None else
                       {"enabled": False, "retrieved": [],
                        "stored": []}),
            "session": log.summary(),
            "chain": log.verify()[1],
            "worktree": ({k: self.task_worktree.get(k) for k in
                          ("id", "branch", "path", "base_ref",
                           "base_commit")}
                         if self.task_worktree else None),
        }
        self._log("team_finished", {"status": status,
                                    "summary": summary,
                                    "rounds": rounds})
        evidence["plugins"] = {
            "enabled": self.plugins is not None,
            "tools": (list(self.plugins.tools())
                      if self.plugins else []),
            "network": getattr(self.operator_policy, "network",
                               None),
            "calls": list(self._plugin_calls)}
        evidence["session"] = EventLog(
            Path(self.session_dir) / "session.jsonl").summary()
        evidence["chain"] = EventLog(
            Path(self.session_dir) / "session.jsonl").verify()[1]
        return TeamResult(status=status, summary=summary, plan=plan,
                          reviews=reviews, rounds=rounds,
                          ledger=self._ledger(), evidence=evidence)
