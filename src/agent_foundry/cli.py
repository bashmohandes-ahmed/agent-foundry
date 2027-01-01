# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""foundry CLI: demo / index / run [--team] [--cheap-model] / replay /
lab / gates / build / undo / tests (discover / affected / run /
flaky) / worktree (create / list / diff / summary / commit / remove /
prune) / team (roles / demo) / routing (rules / explain / demo:
cheap research, strong write/review, per-role cost ledger) /
memory (list / add / search / forget / stats / demo: repo facts,
decisions, failure lessons retrieved by relevance, capped) /
plugins (list / search / fetch / demo: web search + docs fetch
behind the policy network gate)."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from .agent import Agent, Budget
from .blueprint import execute_blueprint, marketplace_blueprint
from .gates import GateContext, run_gates
from .events import EventLog
from .indexer import index_workspace, rank_files
from .lab import Experiment, Lab, builtin_experiments
from .memory import KINDS, MemoryError, MemoryStore
from .plugins import (PluginError, default_registry,
                      fixture_registry)
from .policy import Decision, Policy
from .roles import DEFAULT_ROLES, Team, role_system_prompt
from .routing import (CHEAP, STRONG, ROUTING_RULES, CostLedger,
                      ModelPrice, ModelSpec, RoutedProvider,
                      RoutingError, classify_proposal, decide_route,
                      format_usd, parse_usd_to_micro)
from .providers import MockProvider, OpenAICompatible
from .test_intel import (discover_stacks, flaky_from_history,
                         git_changed_files, load_history,
                         run_test_plan, select_affected)
from .workspace import Workspace, WorkspaceError
from .worktrees import WorktreeError, WorktreeManager


def _demo() -> int:
    """End-to-end proof with no API key: fix a failing module, gated
    by policy, verified by tests, sealed in a hash-chained log."""
    root = Path(tempfile.mkdtemp(prefix="foundry-demo-"))
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b  # bug: subtracts\n")
    (root / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n")
    script = [
        {"thought": "inspect the failing module", "tool": "read_file",
         "args": {"path": "calc.py"}},
        {"thought": "fix the operator", "tool": "patch_file",
         "args": {"path": "calc.py", "old": "return a - b  # bug: subtracts",
                  "new": "return a + b"}},
        {"thought": "try finishing early (gate must reject)", "tool": "finish",
         "args": {"summary": "fixed"}},
        {"thought": "run tests", "tool": "run_command",
         "args": {"command": "python3 -m unittest -q"}},
        {"thought": "verified", "tool": "finish",
         "args": {"summary": "add() now adds; tests green"}},
    ]
    agent = Agent(root, MockProvider(script), policy=Policy(mode="auto"),
                  verify_command="python3 -m unittest -q")
    result = agent.run("Fix add() in calc.py so the tests pass")
    print(f"workspace : {root}")
    print(f"status    : {result.status} in {result.steps} steps, {result.tokens} tokens")
    print(f"summary   : {result.summary}")
    print(f"verified  : {result.evidence['verified']}")
    print(f"chain     : {result.evidence['chain']}")
    print("git_status: " + result.evidence["git_status"])
    return 0 if result.status == "done" and result.evidence["verified"] else 1


def _team_demo() -> int:
    """Offline proof: reviewer blocks a hardcoded patch that passes
    the tests, coder revises, reviewer approves. Separate budgets
    and read-only planner/reviewer throughout."""
    root = Path(tempfile.mkdtemp(prefix="foundry-team-"))
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b  # bug: subtracts\n")
    (root / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n")
    plan = json.dumps({
        "steps": ["fix add() to return a + b", "run the tests"],
        "files": ["calc.py"],
        "acceptance": ["add(2, 3) == 5 for general inputs"],
        "risks": ["hardcoding the test expectation"]})
    providers = {
        "planner": MockProvider([
            {"tool": "read_file", "args": {"path": "calc.py"}},
            {"tool": "finish", "args": {"summary": plan}}]),
        "coder": MockProvider([
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return a - b  # bug: subtracts",
                "new": "return 5  # hardcoded"}},
            {"tool": "run_command",
             "args": {"command": "python3 -m unittest -q"}},
            {"tool": "finish", "args": {"summary": "tests pass"}},
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return 5  # hardcoded",
                "new": "return a + b"}},
            {"tool": "run_command",
             "args": {"command": "python3 -m unittest -q"}},
            {"tool": "finish", "args": {"summary": "add() adds"}},
        ]),
        "reviewer": MockProvider([
            {"tool": "submit_review", "args": {
                "verdict": "block",
                "summary": "hardcoded to the test input",
                "findings": [{"severity": "blocking",
                              "file": "calc.py",
                              "message": "return 5 hardcodes the test "
                                         "expectation; return a + b"}]}},
            {"tool": "submit_review", "args": {
                "verdict": "approve",
                "summary": "general fix, in scope, verified",
                "findings": []}},
        ]),
    }
    team = Team(root, providers, operator_policy=Policy(mode="auto"),
                verify_command="python3 -m unittest -q")
    result = team.run("Fix add() in calc.py so the tests pass")
    print(f"workspace : {root}")
    print(f"status    : {result.status} in {result.rounds} round(s)")
    for review in result.reviews:
        print(f"review r{review['round']}: {review['verdict']} — "
              f"{review['summary']}")
    for role, spent in result.ledger.items():
        print(f"{role:9s} : {spent['steps']}/{spent['max_steps']} steps, "
              f"{spent['tokens']}/{spent['max_tokens']} tokens, "
              f"policy={spent['policy_mode']}")
    print(f"verified  : {result.evidence['verified']}")
    print(f"chain     : {result.evidence['chain']}")
    return 0 if result.status == "done" and result.rounds == 2 else 1


def _team(args) -> int:
    if args.team_cmd == "demo":
        return _team_demo()
    for spec in DEFAULT_ROLES.values():
        print(f"{spec.name:9s} policy={spec.policy_mode:8s} "
              f"budget={spec.default_steps} steps/"
              f"{spec.default_tokens} tokens")
        print(f"{'':9s} {spec.purpose}")
        print(f"{'':9s} tools: {', '.join(spec.tools)}")
    return 0


def _routing_demo() -> int:
    """Offline proof: cheap model reads, its patch/run/finish
    proposals are discarded unexecuted and re-asked to the strong
    model; the ledger prices every call per tier with example
    prices (illustrative only, not any real model's pricing)."""
    root = Path(tempfile.mkdtemp(prefix="foundry-routing-"))
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b  # bug: subtracts\n")
    (root / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n")
    patch = {"tool": "patch_file", "args": {
        "path": "calc.py", "old": "return a - b  # bug: subtracts",
        "new": "return a + b"}}
    cheap = MockProvider([
        {"tool": "read_file", "args": {"path": "calc.py"}},
        patch,  # discarded: cheap may not write
        {"tool": "run_command",
         "args": {"command": "python3 -m unittest -q"}},
        {"tool": "finish", "args": {"summary": "done (cheap claim)"}},
    ], model="mock-cheap", input_tokens=1000, output_tokens=100)
    strong = MockProvider([
        patch,
        {"tool": "run_command",
         "args": {"command": "python3 -m unittest -q"}},
        {"tool": "finish", "args": {"summary": "add() adds; verified"}},
    ], model="mock-strong", input_tokens=1000, output_tokens=200)
    ledger = CostLedger()
    provider = RoutedProvider(
        cheap, strong,
        ModelSpec("mock-cheap", CHEAP,
                  ModelPrice.from_usd_per_million("0.15", "0.60")),
        ModelSpec("mock-strong", STRONG,
                  ModelPrice.from_usd_per_million("2.50", "10.00")),
        ledger=ledger, role="coder")
    agent = Agent(root, provider, policy=Policy(mode="auto"),
                  verify_command="python3 -m unittest -q", role="coder")
    result = agent.run("Fix add() in calc.py so the tests pass")
    summary = ledger.summary()
    print(f"workspace : {root}")
    print(f"status    : {result.status} in {result.steps} steps, "
          f"{result.tokens} tokens (both tiers charged)")
    for e in summary["entries"]:
        print(f"  #{e['seq']} {e['role']:7s} {e['tier']:6s} "
              f"{e['model']:12s} {e['reason']:28s} "
              f"{e['cost_usd']}"
              + ("  DISCARDED" if e["discarded"] else ""))
    for role, spent in summary["by_role"].items():
        print(f"{role:9s} : {spent['calls']} calls "
              f"({spent['discarded_calls']} discarded), "
              f"{spent['known_cost_usd']}")
    print(f"total     : {summary['known_cost_usd']}  "
          f"estimated net savings vs all-strong: "
          f"{summary['estimated_net_savings_usd']}")
    print(f"verified  : {result.evidence['verified']}")
    print(f"chain     : {result.evidence['chain']}")
    ok = (result.status == "done" and result.evidence["verified"]
          and summary["discarded_calls"] == 3)
    return 0 if ok else 1


def _routing(args) -> int:
    if args.routing_cmd == "demo":
        return _routing_demo()
    if args.routing_cmd == "explain":
        decision = decide_route(args.role, args.task, [])
        print(f"role={args.role or 'agent'} next call: "
              f"{decision.tier} ({decision.reason})")
        if args.tool:
            kind = classify_proposal(args.tool)
            print(f"if the cheap model proposes {args.tool!r}: {kind}"
                  + (" — accepted as-is" if kind == "research" else
                     " — discarded, strong model re-asked"))
        return 0
    for reason, text in ROUTING_RULES:
        print(f"{reason:26s} {text}")
    return 0


def _price(in_usd, out_usd, label):
    if (in_usd is None) != (out_usd is None):
        raise RoutingError(
            f"--{label}-input-price and --{label}-output-price "
            "must be given together (USD per 1M tokens)")
    if in_usd is None:
        return None
    return ModelPrice.from_usd_per_million(in_usd, out_usd)


def _routed_factory(args):
    """One shared ledger; a routed provider per role. Without
    --cheap-model both tiers are --model (routing still recorded,
    savings zero). Prices are operator-supplied or unpriced."""
    cheap_model = args.cheap_model or args.model
    strong_model = args.strong_model or args.model
    ledger = CostLedger(
        total_cap_micro=(parse_usd_to_micro(args.max_cost_usd)
                         if args.max_cost_usd else None),
        allow_unpriced=args.allow_unpriced)
    cheap_spec = ModelSpec(
        cheap_model, CHEAP,
        _price(args.cheap_input_price, args.cheap_output_price,
               "cheap"))
    strong_spec = ModelSpec(
        strong_model, STRONG,
        _price(args.strong_input_price, args.strong_output_price,
               "strong"))

    def make(role, system=None):
        return RoutedProvider(
            OpenAICompatible(model=cheap_model,
                             base_url=args.base_url, system=system),
            OpenAICompatible(model=strong_model,
                             base_url=args.base_url, system=system),
            cheap_spec, strong_spec, ledger=ledger, role=role)
    return make, ledger


class _MemoryAwareProvider:
    """Demo provider: if stored memory in the history names the
    fix, patch immediately; otherwise explore first. Deterministic
    and offline — it measures what memory saves, nothing more."""

    name = "memory-aware-mock"

    def __init__(self):
        self._queue: list[dict] | None = None

    def next(self, task, history):
        from .providers import Reply
        if self._queue is None:
            blob = json.dumps(history, default=str)
            patch = {"tool": "patch_file", "args": {
                "path": "calc.py",
                "old": "return a - b  # bug: subtracts",
                "new": "return a + b"}}
            verify = {"tool": "run_command", "args": {
                "command": "python3 -m unittest -q"}}
            finish = {"tool": "finish", "args": {
                "summary": "add() adds; verified"}}
            if "return a + b" in blob and "memory" in blob:
                self._queue = [patch, verify, finish]
            else:
                self._queue = [
                    {"tool": "read_file", "args": {"path": "calc.py"}},
                    {"tool": "search", "args": {"query": "return a"}},
                    {"tool": "remember", "args": {
                        "kind": "fact",
                        "text": "calc.py add() must return a + b; "
                                "verify with python3 -m unittest -q",
                        "tags": ["calc", "add"],
                        "files": ["calc.py"]}},
                    patch, verify, finish]
        return Reply(self._queue.pop(0), input_tokens=100,
                     output_tokens=32, model=self.name)


def _memory_demo() -> int:
    """Offline proof: run 1 explores and remembers; the bug is
    reintroduced; run 2 retrieves the stored fact and finishes
    verified in measurably fewer steps."""
    root = Path(tempfile.mkdtemp(prefix="foundry-memory-"))
    broken = "def add(a, b):\n    return a - b  # bug: subtracts\n"
    (root / "calc.py").write_text(broken)
    (root / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n")
    task = "Fix add() in calc.py so the tests pass"
    first = Agent(root, _MemoryAwareProvider(),
                  policy=Policy(mode="auto"),
                  verify_command="python3 -m unittest -q").run(task)
    (root / "calc.py").write_text(broken)   # same bug, second run
    second = Agent(root, _MemoryAwareProvider(),
                   policy=Policy(mode="auto"),
                   verify_command="python3 -m unittest -q").run(task)
    retrieved = second.evidence["memory"]["retrieved"]
    print(f"workspace : {root}")
    print(f"run 1     : {first.status} in {first.steps} steps "
          f"(explored, remembered "
          f"{len(first.evidence['memory']['stored'])} entries)")
    print(f"run 2     : {second.status} in {second.steps} steps "
          f"(retrieved {len(retrieved)} memor"
          f"{'y' if len(retrieved) == 1 else 'ies'}: "
          f"{', '.join(r['id'] for r in retrieved)})")
    print(f"steps saved: {first.steps - second.steps} "
          f"({first.steps} -> {second.steps}), both verified: "
          f"{first.evidence['verified'] and second.evidence['verified']}")
    print(f"chain     : {second.evidence['chain']}")
    ok = (first.status == second.status == "done"
          and first.evidence["verified"]
          and second.evidence["verified"]
          and retrieved and second.steps < first.steps)
    return 0 if ok else 1


def _memory(args) -> int:
    if args.memory_cmd == "demo":
        return _memory_demo()
    root = Path(args.path)
    store = MemoryStore(root / ".foundry" / "memory.json", root=root)
    try:
        if args.memory_cmd == "add":
            result = store.add(args.kind, args.text, tags=args.tag,
                               files=args.file, key=args.key,
                               source="operator")
            entry = result["entry"]
            print(f"{'stored' if result['created'] else 'reinforced'} "
                  f"{entry['id']} [{entry['kind']}] {entry['text']}")
            if result["superseded"]:
                print(f"superseded: {', '.join(result['superseded'])}")
            if result["pruned"]:
                print(f"pruned (cap): {', '.join(result['pruned'])}")
            return 0
        if args.memory_cmd == "forget":
            gone = store.forget(args.id)
            print(f"forgot {gone['id']} [{gone['kind']}] {gone['text']}")
            return 0
        if args.memory_cmd == "stats":
            print(json.dumps(store.stats(), indent=2))
            return 0
        if args.memory_cmd == "search":
            hits = store.search(args.query, max_items=args.limit,
                                max_tokens=args.max_tokens,
                                touch=not args.no_touch)
            if args.json:
                print(json.dumps(hits, indent=2))
            elif not hits:
                print("no relevant memory for that query")
            for hit in hits:
                print(f"{hit['id']} [{hit['kind']}] "
                      f"score={hit['score']} {hit['text']}")
                print(f"{'':14s} reasons: {', '.join(hit['reasons'])}"
                      + (f"  STALE: {', '.join(hit['stale_files'])}"
                         if hit["stale_files"] else ""))
            return 0
        entries = store.list(kind=args.kind,
                             include_superseded=args.all)
        if args.json:
            print(json.dumps(entries, indent=2))
        elif not entries:
            print("no memory stored for this repo yet")
        for entry in entries:
            mark = "" if entry["status"] == "active" else " (superseded)"
            print(f"{entry['id']} [{entry['kind']}] x"
                  f"{entry['reinforcements']} used={entry['use_count']}"
                  f"{mark} {entry['text']}")
        return 0
    except MemoryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _plugins_demo() -> int:
    """Offline proof: search -> fetch through the network gate
    against a fixture transport (no live network), with policy
    verdicts + plugin calls in the hash-chained log."""
    root = Path(tempfile.mkdtemp(prefix="foundry-plugins-"))
    (root / "app.py").write_text("x = 1\n")
    script = [
        {"thought": "look up the retry policy",
         "tool": "web_search",
         "args": {"query": "retry policy docs", "limit": 5}},
        {"thought": "read the top result",
         "tool": "fetch_url",
         "args": {"url": "https://docs.example.com/retry"}},
        {"thought": "docs read", "tool": "finish",
         "args": {"summary": "retry doubles delay, stops after 3"}},
    ]
    agent = Agent(root, MockProvider(script),
                  policy=Policy(mode="auto", network="allow"),
                  memory=False, plugins=fixture_registry())
    result = agent.run("check the retry policy in the docs")
    calls = result.evidence["plugins"]["calls"]
    events = [ev.kind for ev in agent.log.read()]
    ok, chain = agent.log.verify()
    print("plugins demo (offline fixture transport, no live "
          "network)")
    print(f"status   : {result.status} in {result.steps} steps")
    for call in calls:
        print(f"plugin   : {call['plugin']}.{call['tool']} "
              f"-> {call['target']} ok={call['ok']}")
    print(f"events   : policy_verdict x"
          f"{events.count('policy_verdict')}, plugin_call x"
          f"{events.count('plugin_call')}")
    print(f"chain    : {chain}")
    return 0 if result.status == "done" and ok \
        and len(calls) == 2 and all(c["ok"] for c in calls) else 1


def _plugins(args) -> int:
    if args.plugins_cmd == "demo":
        return _plugins_demo()
    registry = default_registry()
    if args.plugins_cmd == "list":
        print(json.dumps(registry.describe(), indent=2))
        return 0
    # Operator-invoked search/fetch still passes the network gate:
    # --yes is the approval, otherwise prompt (TTY only).
    def approver(what, risk, mode):
        if args.yes:
            return True
        if not sys.stdin.isatty():
            return False
        return input(f"[approve {risk.value}] {what} ? [y/N] "
                     ).lower() == "y"
    policy = Policy(mode="approve", approver=approver,
                    network=args.network)
    if args.plugins_cmd == "search":
        tool, tool_args = "web_search", {"query": args.query,
                                         "limit": args.limit}
    else:
        tool, tool_args = "fetch_url", {"url": args.url,
                                        "max_chars": args.max_chars}
    verdict = policy.classify(tool, tool_args)
    if verdict.decision is not Decision.ALLOW:
        print(f"denied ({verdict.risk.value}): {verdict.reason}",
              file=sys.stderr)
        return 2
    try:
        result = registry.call(tool, tool_args)
    except PluginError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json or tool == "web_search":
        print(json.dumps(result, indent=2))
    else:
        print(result["title"] or result["url"])
        print(result["text"])
    return 0


def _lab(args) -> int:
    if args.lab_cmd == "list":
        for e in builtin_experiments():
            print(f"{e.id:20s} {e.title}")
        return 0
    if args.spec:
        experiments = [Experiment.from_spec(
            json.loads(Path(args.spec).read_text()))]
    else:
        experiments = builtin_experiments()
        if args.experiment:
            wanted = set(args.experiment)
            experiments = [e for e in experiments if e.id in wanted]
            if not experiments:
                print(f"no such experiment: {sorted(wanted)}", file=sys.stderr)
                return 2
    lab = Lab(Path(args.out))
    if args.model:
        # A fresh provider per experiment: providers are stateful.
        reports = [lab.run_experiment(
            e, provider=OpenAICompatible(model=args.model,
                                         base_url=args.base_url),
            provider_label=f"model:{args.model}") for e in experiments]
        summary = {"experiments": len(reports),
                   "passed": sum(1 for r in reports if r["score"]["passed"]),
                   "mean_score": round(sum(r["score"]["total"] for r in reports)
                                       / max(1, len(reports)), 1),
                   "provider": f"model:{args.model}",
                   "results": [{"experiment": r["experiment"],
                                "score": r["score"]["total"],
                                "grade": r["score"]["grade"],
                                "passed": r["score"]["passed"],
                                "steps": r["steps"]} for r in reports]}
        from .lab import render_summary
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / "summary.json").write_text(json.dumps(summary, indent=2))
        (Path(args.out) / "summary.md").write_text(render_summary(summary))
    else:
        summary = lab.run_suite(experiments)
    for r in summary["results"]:
        print(f"{r['experiment']:20s} {r['score']:3d}/100 ({r['grade']}) "
              f"{'PASS' if r['passed'] else 'FAIL'}  steps={r['steps']}")
    print(f"passed {summary['passed']}/{summary['experiments']}  "
          f"mean {summary['mean_score']}/100  provider={summary['provider']}")
    print(f"reports: {args.out}/summary.md")
    return 0 if summary["passed"] == summary["experiments"] else 1


def _gates(args) -> int:
    ctx = GateContext(root=Path(args.path), brief=args.brief,
                      acceptance=args.accept or ["verified before production"],
                      verify_command=args.verify)
    verdict = run_gates(ctx)
    for r in verdict.results:
        print(f"{'PASS' if r.passed else 'FAIL'}  {r.gate:14s} ({r.role})"
              + ("" if r.passed else "  " + "; ".join(r.findings)))
    print("PRODUCTION READY" if verdict.production_ready
          else "NOT production ready")
    return 0 if verdict.production_ready else 1


def _build(args) -> int:
    """Offline demo of the full-system builder: scaffold the example
    marketplace blueprint and run the 7 gates per milestone."""
    report = execute_blueprint(marketplace_blueprint(), Path(args.out))
    for m in report.milestones:
        print(f"{m['milestone']:18s} {m['title']:24s} "
              f"gates {m['gates_passed']}/7")
    print("PRODUCTION READY" if report.production_ready
          else "NOT production ready")
    print(f"output: {args.out}  plan: {args.out}/plan.json")
    return 0 if report.production_ready else 1



def _tests(args) -> int:
    root = Path(args.path)
    if args.tests_cmd == "discover":
        plans = discover_stacks(root)
        if args.json:
            print(json.dumps([p.to_dict() for p in plans], indent=2))
        elif not plans:
            print("no test command discovered (no stack evidence found)")
        for plan in plans:
            print(f"{plan.stack:14s} {plan.command}"
                  f"  [{'targeted' if plan.targeted else 'full-only'}]"
                  f"  evidence: {', '.join(plan.evidence)}")
            for note in plan.notes:
                print(f"{'':14s} note: {note}")
        return 0 if plans else 1
    if args.tests_cmd == "flaky":
        report = flaky_from_history(load_history(root), window=args.window)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"runs considered: {report['runs_considered']}  "
                  f"statuses: {report['statuses']}")
            for f in report["flaky_tests"]:
                print(f"FLAKY {f['test']}  passes={f['passes']} "
                      f"fails={f['fails']}")
            if not report["flaky_tests"]:
                print("no flaky tests in recorded history")
        return 3 if report["flaky_tests"] else 0
    changed = args.changed if args.changed else None
    if args.tests_cmd == "affected":
        sel = select_affected(root, changed or git_changed_files(root))
        if args.json:
            print(json.dumps(sel, indent=2))
        else:
            print(f"changed: {', '.join(sel['changed']) or '(none)'}")
            print(f"selected {sel['selected_count']}/{sel['all_tests_count']} "
                  f"tests  stack={sel['stack']}  targeted={sel['targeted']}")
            for s in sel["selected"]:
                print(f"  {s['path']}  ({'; '.join(s['reasons'])})")
            if sel["escalate_full"]:
                print("ESCALATED to full suite: "
                      + "; ".join(sel["escalation_reasons"]))
            print(f"command: {sel['command']}")
        return 0
    # run: exit 0 only on a stable pass; 3 = flaky (never verified)
    report = run_test_plan(root, changed=changed, full=args.full,
                           repeats=args.repeats, timeout=args.timeout)
    sel, assessment = report["selection"], report["assessment"]
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"command : {report['command']}")
        print(f"selected: {sel['selected_count']}/{sel['all_tests_count']} "
              f"tests  targeted={sel['targeted']}  "
              f"escalate_full={sel['escalate_full']}")
        print(f"status  : {assessment['status']}  "
              f"exit_codes={assessment['exit_codes']}  "
              f"counts_as_verified={assessment['counts_as_verified']}")
        for name in assessment["flaky_tests"]:
            print(f"FLAKY   : {name}")
        if assessment["note"]:
            print(f"note    : {assessment['note']}")
    return {"stable_pass": 0, "flaky": 3}.get(assessment["status"], 1)


def _worktree(args) -> int:
    try:
        mgr = WorktreeManager(Path(args.path))
        cmd = args.worktree_cmd
        if cmd == "create":
            wt = mgr.create(args.task, base_ref=args.base)
            print(json.dumps(wt.to_dict(), indent=2))
            if wt.base_dirty:
                print("note: main checkout had uncommitted changes "
                      f"({', '.join(wt.base_dirty)}); they were NOT "
                      "carried into the task worktree", file=sys.stderr)
            return 0
        if cmd == "list":
            entries = mgr.list(include_removed=args.all)
            if args.json:
                print(json.dumps(entries, indent=2))
            elif not entries:
                print("no task worktrees")
            for e in entries:
                print(f"{e['id']:32s} {e['status']:8s} {e['branch']}  {e['path']}")
            return 0
        if cmd == "diff":
            review = mgr.diff(args.id)
            if args.json:
                print(json.dumps(review, indent=2))
            else:
                print(f"{review['branch']} vs {review['base_ref']} "
                      f"({review['base_commit'][:12]}): "
                      f"+{review['insertions']} / -{review['deletions']} "
                      f"in {len(review['files'])} file(s), "
                      f"{len(review['commits_ahead'])} commit(s) ahead")
                print(review["diff"] or "(no changes)")
                if review["diff_truncated"]:
                    print("[diff truncated]")
            return 0
        if cmd == "summary":
            summary = mgr.summary(args.id, verification=args.verification)
            if args.json:
                print(json.dumps(summary, indent=2))
            else:
                print(f"# {summary['title']}\n")
                print(summary["body_markdown"])
            return 0
        if cmd == "commit":
            print(json.dumps(mgr.commit(args.id, args.message), indent=2))
            return 0
        if cmd == "remove":
            print(json.dumps(mgr.remove(
                args.id, force=args.force,
                delete_branch=args.delete_branch), indent=2))
            return 0
        if cmd == "prune":
            print(json.dumps(mgr.prune(), indent=2))
            return 0
    except WorktreeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundry", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run the self-contained end-to-end demo")
    p_index = sub.add_parser("index", help="index a workspace")
    p_index.add_argument("path", nargs="?", default=".")
    p_index.add_argument("--task", default="")
    p_run = sub.add_parser("run", help="run a task with a real model")
    p_run.add_argument("task")
    p_run.add_argument("--path", default=".")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--base-url", default="https://api.openai.com/v1")
    p_run.add_argument("--mode", choices=["observe", "approve", "auto"],
                       default="approve")
    p_run.add_argument("--verify", default=None,
                       help="command that must pass after the last write")
    p_run.add_argument("--max-steps", type=int, default=40)
    p_run.add_argument("--max-tokens", type=int, default=200_000)
    p_run.add_argument("--worktree", action="store_true",
                       help="run the task in an isolated git worktree on "
                            "its own foundry/<slug> branch (main checkout "
                            "untouched); the worktree is kept for review")
    p_run.add_argument("--base", default="HEAD",
                       help="base ref for --worktree (default HEAD)")
    p_run.add_argument("--team", action="store_true",
                       help="planner/coder/reviewer roles with "
                            "separate budgets and policies; reviewer "
                            "can block the patch (Day 5)")
    p_run.add_argument("--max-revisions", type=int, default=2,
                       help="reviewer-block revision rounds for --team")
    p_run.add_argument("--cheap-model", default=None,
                       help="cheap model for search/read steps "
                            "(default: --model for both tiers)")
    p_run.add_argument("--strong-model", default=None,
                       help="strong model for patch/review "
                            "(default: --model)")
    for tier in ("cheap", "strong"):
        p_run.add_argument(f"--{tier}-input-price", default=None,
                           help=f"{tier} input price, USD per 1M "
                                "tokens (with the output price)")
        p_run.add_argument(f"--{tier}-output-price", default=None,
                           help=f"{tier} output price, USD per 1M "
                                "tokens")
    p_run.add_argument("--max-cost-usd", default=None,
                       help="hard total cost cap in USD; needs "
                            "prices for both models unless "
                            "--allow-unpriced")
    p_run.add_argument("--no-memory", action="store_true",
                       help="disable persistent repo memory "
                            "(Day 7) for this run")
    p_run.add_argument("--memory-items", type=int, default=8,
                       help="max memory entries injected per run")
    p_run.add_argument("--memory-tokens", type=int, default=1200,
                       help="max estimated memory tokens injected")
    p_run.add_argument("--network", choices=["off", "ask", "allow"],
                       default="ask",
                       help="browser plugin network gate: off = "
                            "nothing leaves the machine, ask = "
                            "approve each call (default), allow = "
                            "pre-approved research traffic")
    p_run.add_argument("--no-plugins", action="store_true",
                       help="remove plugin tools (web_search / "
                            "fetch_url) entirely")
    p_run.add_argument("--allow-unpriced", action="store_true",
                       help="allow a cost cap while some calls are "
                            "unpriced (cap then covers known spend "
                            "only)")
    p_lab = sub.add_parser("lab", help="software engineer lab: planner/coder/"
                                       "reviewer/tester pipeline + scoring")
    lab_sub = p_lab.add_subparsers(dest="lab_cmd", required=True)
    lab_sub.add_parser("list", help="list built-in experiments")
    p_lab_run = lab_sub.add_parser("run", help="run experiments, write reports")
    p_lab_run.add_argument("--experiment", action="append", default=[],
                           help="experiment id (repeatable); default: all")
    p_lab_run.add_argument("--spec", default=None,
                           help="JSON file with a custom experiment spec")
    p_lab_run.add_argument("--out", default="lab-runs",
                           help="output directory for workspaces + reports")
    p_lab_run.add_argument("--model", default=None,
                           help="real model via OpenAI-compatible endpoint; "
                                "omit for the deterministic offline mock")
    p_lab_run.add_argument("--base-url", default="https://api.openai.com/v1")
    p_gates = sub.add_parser("gates", help="run the 7 review gates before production")
    p_gates.add_argument("path", nargs="?", default=".")
    p_gates.add_argument("--brief", default="Verify this project completely before production release.")
    p_gates.add_argument("--accept", action="append", default=[])
    p_gates.add_argument("--verify", default="python3 -m unittest discover -s tests -q")
    p_build = sub.add_parser("build", help="full-system builder demo (example marketplace blueprint, scaffold + gates)")
    p_build.add_argument("--out", default="build-demo")
    for name, help_text in (
            ("undo", "undo the last patch transaction in a workspace (byte-exact)"),
            ("redo", "redo the last undone patch transaction"),
            ("patch-history", "list undo/redo patch transactions")):
        p_patch = sub.add_parser(name, help=help_text)
        p_patch.add_argument("path", nargs="?", default=".")
        if name != "patch-history":
            p_patch.add_argument("--force", action="store_true",
                                 help="overwrite files changed since the transaction")
    p_tests = sub.add_parser(
        "tests", help="test intelligence: discover commands, select "
                      "affected tests, run them, detect flakes")
    tests_sub = p_tests.add_subparsers(dest="tests_cmd", required=True)
    for name, help_text in (
            ("discover", "discover test commands per stack from repo evidence"),
            ("affected", "select only the tests a change can affect"),
            ("run", "run affected (or full) tests; repeats detect flakes"),
            ("flaky", "flaky tests from recorded run history")):
        p_t = tests_sub.add_parser(name, help=help_text)
        p_t.add_argument("path", nargs="?", default=".")
        p_t.add_argument("--json", action="store_true")
        if name in {"affected", "run"}:
            p_t.add_argument("--changed", nargs="*", default=None,
                             help="changed files (default: git status)")
        if name == "run":
            p_t.add_argument("--full", action="store_true",
                             help="run the full suite instead of affected")
            p_t.add_argument("--repeats", type=int, default=1,
                             help="repeat the run to detect flaky tests")
            p_t.add_argument("--timeout", type=int, default=300)
        if name == "flaky":
            p_t.add_argument("--window", type=int, default=20)
    p_wt = sub.add_parser(
        "worktree", help="git worktree isolation: one task, one "
                         "worktree, one branch")
    wt_sub = p_wt.add_subparsers(dest="worktree_cmd", required=True)
    p_wt_create = wt_sub.add_parser("create", help="create a task worktree")
    p_wt_create.add_argument("task")
    p_wt_create.add_argument("--path", default=".",
                             help="main repository checkout")
    p_wt_create.add_argument("--base", default="HEAD")
    for name, help_text in (
            ("list", "list task worktrees"),
            ("diff", "diff review vs the pinned base commit"),
            ("summary", "PR-ready summary (title + markdown body)"),
            ("commit", "commit all worktree changes (secrets refused)"),
            ("remove", "remove a task worktree"),
            ("prune", "prune stale registrations, report missing")):
        p_w = wt_sub.add_parser(name, help=help_text)
        if name not in {"list", "prune"}:
            p_w.add_argument("id", help="task id or foundry/<slug> branch")
        p_w.add_argument("--path", default=".",
                         help="main repository checkout")
        if name in {"list", "diff", "summary"}:
            p_w.add_argument("--json", action="store_true")
        if name == "list":
            p_w.add_argument("--all", action="store_true",
                             help="include removed worktrees")
        if name == "summary":
            p_w.add_argument("--verification", default=None,
                             help="verification actually performed; "
                                  "omitted means the summary says so")
        if name == "commit":
            p_w.add_argument("-m", "--message", required=True)
        if name == "remove":
            p_w.add_argument("--force", action="store_true",
                             help="discard uncommitted changes / "
                                  "unmerged branch")
            p_w.add_argument("--delete-branch", action="store_true")
    p_team = sub.add_parser(
        "team", help="multi-agent roles: planner / coder / reviewer")
    team_sub = p_team.add_subparsers(dest="team_cmd", required=True)
    team_sub.add_parser("roles", help="list roles, tools, budgets, policies")
    team_sub.add_parser("demo", help="offline proof: reviewer blocks a "
                                     "hardcoded patch, coder revises")
    p_routing = sub.add_parser(
        "routing", help="model routing: cheap research, strong "
                        "write/review, per-role cost ledger")
    routing_sub = p_routing.add_subparsers(dest="routing_cmd",
                                           required=True)
    routing_sub.add_parser("rules", help="list the routing rules")
    routing_sub.add_parser(
        "demo", help="offline proof: cheap proposals to write are "
                     "discarded, strong model decides, ledger priced")
    p_explain = routing_sub.add_parser(
        "explain", help="which tier makes the next call, and why")
    p_explain.add_argument("--role", default=None,
                           choices=["planner", "coder", "reviewer"])
    p_explain.add_argument("--task", default="")
    p_explain.add_argument("--tool", default=None,
                           help="also classify a cheap proposal")
    p_memory = sub.add_parser(
        "memory", help="persistent memory: repo facts, decisions, "
                       "failure lessons")
    memory_sub = p_memory.add_subparsers(dest="memory_cmd",
                                         required=True)
    memory_sub.add_parser(
        "demo", help="offline proof: second run uses stored facts "
                     "in fewer steps")
    for name, help_text in (
            ("list", "list stored memory"),
            ("add", "store a fact / decision / lesson"),
            ("search", "retrieve memory relevant to a query"),
            ("forget", "delete one entry by id (unique prefix ok)"),
            ("stats", "store size, kinds, caps")):
        p_m = memory_sub.add_parser(name, help=help_text)
        p_m.add_argument("--path", default=".",
                         help="repository checkout")
        if name == "list":
            p_m.add_argument("--kind", choices=list(KINDS),
                             default=None)
            p_m.add_argument("--all", action="store_true",
                             help="include superseded entries")
            p_m.add_argument("--json", action="store_true")
        if name == "add":
            p_m.add_argument("text")
            p_m.add_argument("--kind", choices=list(KINDS),
                             default="fact")
            p_m.add_argument("--tag", action="append", default=[])
            p_m.add_argument("--file", action="append", default=[])
            p_m.add_argument("--key", default=None,
                             help="same-key entry supersedes the old")
        if name == "search":
            p_m.add_argument("query")
            p_m.add_argument("--limit", type=int, default=8)
            p_m.add_argument("--max-tokens", type=int, default=1200)
            p_m.add_argument("--no-touch", action="store_true",
                             help="do not count this as a use")
            p_m.add_argument("--json", action="store_true")
        if name == "forget":
            p_m.add_argument("id")
    p_plugins = sub.add_parser(
        "plugins", help="browser/tool plugins: web search + docs "
                        "fetch behind the network gate")
    plugins_sub = p_plugins.add_subparsers(dest="plugins_cmd",
                                           required=True)
    plugins_sub.add_parser("list", help="list plugins and tools")
    plugins_sub.add_parser(
        "demo", help="offline proof: search + fetch through the "
                     "gate, verdicts in the log")
    for name, help_text in (("search", "web search (network-gated)"),
                            ("fetch", "fetch a docs page as text "
                                      "(network-gated)")):
        p_pl = plugins_sub.add_parser(name, help=help_text)
        p_pl.add_argument("query" if name == "search" else "url")
        if name == "search":
            p_pl.add_argument("--limit", type=int, default=5)
        else:
            p_pl.add_argument("--max-chars", type=int, default=8000)
        p_pl.add_argument("--network",
                          choices=["off", "ask", "allow"],
                          default="ask")
        p_pl.add_argument("--yes", action="store_true",
                          help="approve this network call")
        p_pl.add_argument("--json", action="store_true")
    p_replay = sub.add_parser("replay", help="print a session log")
    p_replay.add_argument("path", help="workspace path (reads .foundry/session.jsonl)")
    args = parser.parse_args(argv)

    if args.cmd == "plugins":
        return _plugins(args)
    if args.cmd == "memory":
        return _memory(args)
    if args.cmd == "routing":
        return _routing(args)
    if args.cmd == "team":
        return _team(args)
    if args.cmd == "worktree":
        return _worktree(args)
    if args.cmd == "tests":
        return _tests(args)
    if args.cmd == "gates":
        return _gates(args)
    if args.cmd == "build":
        return _build(args)
    if args.cmd == "lab":
        return _lab(args)
    if args.cmd == "demo":
        return _demo()
    if args.cmd == "index":
        idx = index_workspace(Workspace(Path(args.path)))
        print(json.dumps({k: idx[k] for k in
                          ("file_count", "languages", "symbol_count")}, indent=2))
        if args.task:
            print(json.dumps(rank_files(idx, args.task), indent=2))
        return 0
    if args.cmd in {"undo", "redo", "patch-history"}:
        ws = Workspace(Path(args.path))
        try:
            if args.cmd == "patch-history":
                print(json.dumps(ws.patch_history(), indent=2))
                return 0
            fn = ws.undo_patch if args.cmd == "undo" else ws.redo_patch
            print(json.dumps(fn(force=args.force), indent=2))
            return 0
        except WorkspaceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if args.cmd == "replay":
        log = EventLog(Path(args.path) / ".foundry" / "session.jsonl")
        for ev in log.read():
            print(f"{ev.seq:3d} {ev.kind:18s} {json.dumps(ev.payload)[:160]}")
        ok, msg = log.verify()
        print(("OK  " if ok else "BAD ") + msg)
        return 0 if ok else 1
    if args.cmd == "run":
        def approver(what: str, risk, mode: str) -> bool:
            return input(f"[approve {risk.value}] {what} ? [y/N] ").lower() == "y"
        run_path, task_worktree = Path(args.path), None
        if args.worktree:
            try:
                wt = WorktreeManager(run_path).create(args.task,
                                                      base_ref=args.base)
            except WorktreeError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            run_path, task_worktree = Path(wt.path), wt.to_dict()
            print(f"isolated worktree: {wt.path} on {wt.branch} "
                  f"(base {wt.base_ref} {wt.base_commit[:12]}); "
                  "kept for review", file=sys.stderr)
        try:
            make_routed, ledger = _routed_factory(args)
        except RoutingError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.team:
            providers = {
                name: make_routed(name,
                                  system=role_system_prompt(spec))
                for name, spec in DEFAULT_ROLES.items()}
            team = Team(
                run_path, providers,
                operator_policy=Policy(mode=args.mode,
                                       approver=approver,
                                       network=args.network),
                budgets={"coder": Budget(max_steps=args.max_steps,
                                         max_tokens=args.max_tokens)},
                verify_command=args.verify,
                max_revisions=args.max_revisions,
                task_worktree=task_worktree, cost_ledger=ledger,
                memory=not args.no_memory,
                memory_max_items=args.memory_items,
                memory_max_tokens=args.memory_tokens,
                plugins=not args.no_plugins)
            result = team.run(args.task)
            print(json.dumps(result.to_dict(), indent=2, default=str))
            return 0 if result.status == "done" else 1
        agent = Agent(run_path, make_routed("agent"),
                      policy=Policy(mode=args.mode,
                                    approver=approver,
                                    network=args.network),
                      budget=Budget(max_steps=args.max_steps,
                                    max_tokens=args.max_tokens),
                      verify_command=args.verify,
                      task_worktree=task_worktree,
                      memory=not args.no_memory,
                      memory_max_items=args.memory_items,
                      memory_max_tokens=args.memory_tokens,
                      plugins=not args.no_plugins)
        result = agent.run(args.task)
        print(json.dumps({"status": result.status, "summary": result.summary,
                          "steps": result.steps, "tokens": result.tokens,
                          "evidence": result.evidence}, indent=2, default=str))
        return 0 if result.status == "done" else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
