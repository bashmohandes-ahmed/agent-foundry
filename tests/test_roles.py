# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_foundry.agent import Budget
from agent_foundry.cli import main as cli_main
from agent_foundry.events import EventLog
from agent_foundry.policy import Decision, Policy
from agent_foundry.providers import MockProvider
from agent_foundry.roles import (CODER, DEFAULT_ROLES, PLANNER, REVIEWER,
                                 RoleError, RolePolicy, Team,
                                 diff_snapshots, guardrail_findings,
                                 parse_plan, parse_review, role_system_prompt,
                                 snapshot)

VERIFY = "python3 -m unittest -q"
PLAN = json.dumps({
    "steps": ["fix add() to return a + b", "run tests"],
    "files": ["calc.py"],
    "acceptance": ["add works for general inputs"],
    "risks": ["hardcoding"]})


def fixture() -> Path:
    root = Path(tempfile.mkdtemp())
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b  # bug\n")
    (root / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n")
    return root


def planner_provider(plan=PLAN):
    return MockProvider([
        {"tool": "read_file", "args": {"path": "calc.py"}},
        {"tool": "finish", "args": {"summary": plan}}])


def coder_fixing():
    return MockProvider([
        {"tool": "patch_file", "args": {
            "path": "calc.py", "old": "return a - b  # bug",
            "new": "return a + b"}},
        {"tool": "run_command", "args": {"command": VERIFY}},
        {"tool": "finish", "args": {"summary": "fixed"}}])


def reviewer_approving():
    return MockProvider([{"tool": "submit_review", "args": {
        "verdict": "approve", "summary": "good", "findings": []}}])


def team(root, providers, **kw):
    kw.setdefault("operator_policy", Policy(mode="auto"))
    kw.setdefault("verify_command", VERIFY)
    return Team(root, providers, **kw)


class RecordingProvider:
    name = "recording"

    def __init__(self, script):
        self.inner = MockProvider(script)
        self.tasks = []

    def next(self, task, history):
        self.tasks.append(task)
        return self.inner.next(task, history)


class TestParsing(unittest.TestCase):
    def test_structured_plan_validated(self):
        plan = parse_plan(PLAN)
        self.assertTrue(plan["structured"])
        self.assertEqual(plan["files"], ["calc.py"])
        self.assertEqual(len(plan["steps"]), 2)

    def test_prose_plan_has_no_scope(self):
        plan = parse_plan("just fix it")
        self.assertFalse(plan["structured"])
        self.assertEqual(plan["files"], [])

    def test_empty_and_escaping_plans_rejected(self):
        with self.assertRaises(RoleError):
            parse_plan("  ")
        with self.assertRaises(RoleError):
            parse_plan(json.dumps({"steps": ["x"],
                                   "files": ["../evil.py"]}))
        with self.assertRaises(RoleError):
            parse_plan(json.dumps({"steps": [], "files": []}))

    def test_review_validation(self):
        ok = parse_review({"verdict": "approve", "summary": "s",
                           "findings": []})
        self.assertEqual(ok["verdict"], "approve")
        with self.assertRaises(RoleError):      # block, no findings
            parse_review({"verdict": "block", "findings": []})
        with self.assertRaises(RoleError):      # bad verdict
            parse_review({"verdict": "maybe", "findings": []})
        with self.assertRaises(RoleError):      # bad severity
            parse_review({"verdict": "block", "findings": [
                {"severity": "fatal", "message": "x"}]})

    def test_blocking_finding_coerces_approve_to_block(self):
        review = parse_review({"verdict": "approve", "findings": [
            {"severity": "blocking", "file": "a.py",
             "message": "wrong"}]})
        self.assertEqual(review["verdict"], "block")
        self.assertTrue(review["coerced"])


class TestRolePolicy(unittest.TestCase):
    def test_planner_and_reviewer_cannot_write_or_execute(self):
        for spec in (PLANNER, REVIEWER):
            policy = RolePolicy(spec, Policy(mode="auto"))
            for tool, args in (
                    ("write_file", {"path": "a.py", "content": "x"}),
                    ("patch_file", {"path": "a.py", "old": "x",
                                    "new": "y"}),
                    ("run_command", {"command": "python3 -m unittest"}),
                    ("run_tests", {})):
                verdict = policy.classify(tool, args)
                self.assertIs(verdict.decision, Decision.DENY,
                              f"{spec.name} {tool}")
                self.assertIn(spec.name, verdict.reason)

    def test_only_reviewer_submits_review(self):
        for spec in (PLANNER, CODER):
            verdict = RolePolicy(spec, Policy(mode="auto")).classify(
                "submit_review", {"verdict": "approve"})
            self.assertIs(verdict.decision, Decision.DENY)
        verdict = RolePolicy(REVIEWER, Policy(mode="observe")).classify(
            "submit_review", {"verdict": "approve"})
        self.assertIs(verdict.decision, Decision.ALLOW)

    def test_coder_inherits_operator_mode(self):
        auto = RolePolicy(CODER, Policy(mode="auto"))
        self.assertIs(auto.classify(
            "write_file", {"path": "a.py"}).decision, Decision.ALLOW)
        observe = RolePolicy(CODER, Policy(mode="observe"))
        self.assertIs(observe.classify(
            "write_file", {"path": "a.py"}).decision, Decision.DENY)

    def test_role_prompts_state_the_separation(self):
        self.assertIn("PLANNER", role_system_prompt(PLANNER))
        self.assertIn("read-only", role_system_prompt(PLANNER))
        self.assertIn("submit_review", role_system_prompt(REVIEWER))
        self.assertIn("cannot approve your own",
                      role_system_prompt(CODER))
        self.assertEqual(set(DEFAULT_ROLES),
                         {"planner", "coder", "reviewer"})


class TestGuardrailsAndDiff(unittest.TestCase):
    def test_snapshot_diff_kinds_and_foundry_excluded(self):
        root = fixture()
        before = snapshot(root)
        (root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (root / "new.py").write_text("x = 1\n")
        (root / "test_calc.py").unlink()
        (root / ".foundry").mkdir()
        (root / ".foundry" / "session.jsonl").write_text("{}\n")
        measured = diff_snapshots(before, snapshot(root))
        kinds = {c["path"]: c["kind"]
                 for c in measured["changed_files"]}
        self.assertEqual(kinds, {"calc.py": "modified",
                                 "new.py": "created",
                                 "test_calc.py": "deleted"})
        self.assertIn("+    return a + b", measured["diff"])

    def test_guardrails_scope_secret_deleted_test_unverified(self):
        plan = {"files": ["calc.py"]}
        measured = {
            "changed_files": [
                {"path": "calc.py", "kind": "modified"},
                {"path": "other.py", "kind": "created"},
                {"path": "test_calc.py", "kind": "deleted"}],
            "diff": "+api_key = 'sk-live-1234567890abcdef'\n"}
        findings = guardrail_findings(
            plan, measured,
            {"verify_command": VERIFY, "verified": False})
        messages = " | ".join(f["message"] for f in findings)
        self.assertIn("outside the planner's declared scope", messages)
        self.assertIn("test file deleted", messages)
        self.assertIn("secret-like content", messages)
        self.assertNotIn("sk-live", messages)   # value never echoed
        self.assertIn("not verified", messages)
        self.assertTrue(all(f["source"] == "engine"
                            and f["severity"] == "blocking"
                            for f in findings))

    def test_guardrail_empty_diff_blocks(self):
        findings = guardrail_findings(
            {"files": []}, {"changed_files": [], "diff": ""},
            {"verify_command": None, "verified": True})
        self.assertEqual(len(findings), 1)
        self.assertIn("empty", findings[0]["message"])


class TestTeamFlow(unittest.TestCase):
    def test_reviewer_blocks_bad_patch_coder_revises(self):
        root = fixture()
        coder = RecordingProvider([
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return a - b  # bug",
                "new": "return 5  # hardcoded"}},
            {"tool": "run_command", "args": {"command": VERIFY}},
            {"tool": "finish", "args": {"summary": "tests pass"}},
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return 5  # hardcoded",
                "new": "return a + b"}},
            {"tool": "run_command", "args": {"command": VERIFY}},
            {"tool": "finish", "args": {"summary": "general fix"}},
        ])
        reviewer = MockProvider([
            {"tool": "submit_review", "args": {
                "verdict": "block", "summary": "hardcoded",
                "findings": [{"severity": "blocking",
                              "file": "calc.py",
                              "message": "return 5 hardcodes the test"}]}},
            {"tool": "submit_review", "args": {
                "verdict": "approve", "summary": "general now",
                "findings": []}},
        ])
        result = team(root, {"planner": planner_provider(),
                             "coder": coder,
                             "reviewer": reviewer}).run("fix add")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.rounds, 2)
        self.assertEqual([r["verdict"] for r in result.reviews],
                         ["block", "approve"])
        self.assertIn("return a + b", (root / "calc.py").read_text())
        self.assertTrue(result.evidence["verified"])
        # plan is the coder's contract; findings reach round 2
        self.assertIn('"files"', coder.tasks[0])
        self.assertTrue(any("hardcodes the test" in t
                            for t in coder.tasks))
        # separate ledgers, planner/reviewer forced observe
        self.assertEqual(result.ledger["planner"]["policy_mode"],
                         "observe")
        self.assertEqual(result.ledger["reviewer"]["policy_mode"],
                         "observe")
        self.assertEqual(result.ledger["coder"]["policy_mode"], "auto")
        self.assertGreater(result.ledger["coder"]["steps"],
                           result.ledger["planner"]["steps"])
        # one hash-chained log, role-tagged
        log = EventLog(root / ".foundry" / "session.jsonl")
        self.assertTrue(log.verify()[0])
        kinds = [e.kind for e in log.read()]
        for kind in ("team_started", "plan_accepted",
                     "review_verdict", "team_finished"):
            self.assertIn(kind, kinds)
        roles = {e.payload.get("role") for e in log.read()
                 if e.kind == "action_proposed"}
        self.assertEqual(roles, {"planner", "coder", "reviewer"})

    def test_blocked_after_revisions_is_not_done(self):
        root = fixture()
        reviewer = MockProvider([{"tool": "submit_review", "args": {
            "verdict": "block", "summary": "still wrong",
            "findings": [{"severity": "blocking", "file": "calc.py",
                          "message": "no"}]}}])
        result = team(root, {"planner": planner_provider(),
                             "coder": coder_fixing(),
                             "reviewer": reviewer},
                      max_revisions=0).run("fix add")
        self.assertEqual(result.status, "blocked_by_reviewer")
        self.assertTrue(result.evidence["verified"])  # tests passed
        self.assertIn("NOT done", result.summary)

    def test_engine_guardrail_overrides_model_approve(self):
        root = fixture()
        coder = MockProvider([
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return a - b  # bug",
                "new": "return a + b"}},
            {"tool": "write_file", "args": {
                "path": "extra.py", "content": "x = 1\n"}},
            {"tool": "run_command", "args": {"command": VERIFY}},
            {"tool": "finish", "args": {"summary": "done plus extra"}},
        ])
        result = team(root, {"planner": planner_provider(),
                             "coder": coder,
                             "reviewer": reviewer_approving()},
                      max_revisions=0).run("fix add")
        self.assertEqual(result.status, "blocked_by_reviewer")
        review = result.reviews[0]
        self.assertEqual(review["model_verdict"], "approve")
        self.assertEqual(review["verdict"], "block")
        self.assertTrue(any(f["source"] == "engine"
                            for f in review["findings"]))

    def test_planner_write_attempt_denied(self):
        root = fixture()
        planner = MockProvider([
            {"tool": "write_file", "args": {
                "path": "calc.py", "content": "hacked\n"}},
            {"tool": "finish", "args": {"summary": PLAN}}])
        result = team(root, {"planner": planner,
                             "coder": coder_fixing(),
                             "reviewer": reviewer_approving()}
                      ).run("fix add")
        self.assertEqual(result.status, "done")
        self.assertNotIn("hacked", (root / "calc.py").read_text())

    def test_reviewer_write_attempt_denied(self):
        root = fixture()
        reviewer = MockProvider([
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return a + b",
                "new": "return 0"}},
            {"tool": "submit_review", "args": {
                "verdict": "approve", "summary": "ok",
                "findings": []}}])
        result = team(root, {"planner": planner_provider(),
                             "coder": coder_fixing(),
                             "reviewer": reviewer}).run("fix add")
        self.assertEqual(result.status, "done")
        self.assertIn("return a + b", (root / "calc.py").read_text())

    def test_planner_budget_exhausted_coder_never_runs(self):
        root = fixture()
        planner = MockProvider(
            [{"tool": "list_files", "args": {}}] * 10)
        result = team(
            root, {"planner": planner, "coder": coder_fixing(),
                   "reviewer": reviewer_approving()},
            budgets={"planner": Budget(max_steps=2,
                                       max_tokens=100_000)}
        ).run("fix add")
        self.assertEqual(result.status, "planner_failed")
        self.assertEqual(result.ledger["coder"]["steps"], 0)
        self.assertIn("return a - b", (root / "calc.py").read_text())

    def test_planner_token_budget_is_separate(self):
        root = fixture()
        result = team(
            root, {"planner": planner_provider(),
                   "coder": coder_fixing(),
                   "reviewer": reviewer_approving()},
            budgets={"planner": Budget(max_steps=12, max_tokens=1)}
        ).run("fix add")
        self.assertEqual(result.status, "planner_failed")
        self.assertEqual(result.ledger["coder"]["tokens"], 0)

    def test_reviewer_without_verdict_is_inconclusive(self):
        root = fixture()
        reviewer = MockProvider([
            {"tool": "finish", "args": {"summary": "looks fine"}}])
        result = team(root, {"planner": planner_provider(),
                             "coder": coder_fixing(),
                             "reviewer": reviewer}).run("fix add")
        self.assertEqual(result.status, "reviewer_inconclusive")
        self.assertEqual(result.reviews[0]["verdict"], "inconclusive")

    def test_coder_budget_cumulative_across_rounds(self):
        root = fixture()
        coder = MockProvider([
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return a - b  # bug",
                "new": "return 5"}},
            {"tool": "run_command", "args": {"command": VERIFY}},
            {"tool": "finish", "args": {"summary": "v1"}},
            {"tool": "patch_file", "args": {
                "path": "calc.py", "old": "return 5",
                "new": "return a + b"}},
            {"tool": "run_command", "args": {"command": VERIFY}},
            {"tool": "finish", "args": {"summary": "v2"}},
        ])
        reviewer = MockProvider([{"tool": "submit_review", "args": {
            "verdict": "block", "summary": "hardcoded",
            "findings": [{"severity": "blocking", "file": "calc.py",
                          "message": "hardcoded"}]}}])
        result = team(
            root, {"planner": planner_provider(), "coder": coder,
                   "reviewer": reviewer},
            budgets={"coder": Budget(max_steps=3,
                                     max_tokens=100_000)}
        ).run("fix add")
        self.assertEqual(result.status, "coder_failed")
        self.assertEqual(result.rounds, 2)
        self.assertEqual(result.ledger["coder"]["steps"], 3)

    def test_missing_provider_rejected(self):
        with self.assertRaises(RoleError):
            Team(fixture(), {"planner": planner_provider()})

    def test_coder_failure_skips_reviewer_approval(self):
        root = fixture()
        coder = MockProvider(
            [{"tool": "list_files", "args": {}}] * 5)
        result = team(
            root, {"planner": planner_provider(), "coder": coder,
                   "reviewer": reviewer_approving()},
            budgets={"coder": Budget(max_steps=2,
                                     max_tokens=100_000)}
        ).run("fix add")
        self.assertEqual(result.status, "coder_failed")
        self.assertEqual(result.reviews, [])


class TestTeamCli(unittest.TestCase):
    def test_team_roles_and_demo(self):
        self.assertEqual(cli_main(["team", "roles"]), 0)
        self.assertEqual(cli_main(["team", "demo"]), 0)

    def test_gates_cli_does_not_crash(self):
        root = fixture()
        code = cli_main(["gates", str(root), "--verify", VERIFY])
        self.assertIn(code, (0, 1))


if __name__ == "__main__":
    unittest.main()
