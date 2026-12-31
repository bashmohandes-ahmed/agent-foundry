# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
"""Day 6: model routing (cheap research / strong write+review)
and the per-role cost ledger."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_foundry.agent import Agent
from agent_foundry.cli import main as cli_main
from agent_foundry.events import EventLog
from agent_foundry.policy import Policy
from agent_foundry.providers import MockProvider
from agent_foundry.roles import READ_TOOLS, Team
from agent_foundry.routing import (
    CHEAP, RESEARCH_TOOLS, STRONG, CostBudgetExceeded, CostLedger,
    ModelPrice, ModelSpec, RoutedProvider, RoutingError,
    classify_proposal, decide_route, format_usd, parse_usd_to_micro)

CHEAP_PRICE = ModelPrice.from_usd_per_million("0.15", "0.60")
STRONG_PRICE = ModelPrice.from_usd_per_million("2.50", "10.00")


def routed(cheap_script, strong_script, role="coder", ledger=None,
           cheap_price=CHEAP_PRICE, strong_price=STRONG_PRICE,
           cheap_tokens=(1000, 100), strong_tokens=(1000, 200)):
    return RoutedProvider(
        MockProvider(cheap_script, model="mock-cheap",
                     input_tokens=cheap_tokens[0],
                     output_tokens=cheap_tokens[1]),
        MockProvider(strong_script, model="mock-strong",
                     input_tokens=strong_tokens[0],
                     output_tokens=strong_tokens[1]),
        ModelSpec("mock-cheap", CHEAP, cheap_price),
        ModelSpec("mock-strong", STRONG, strong_price),
        ledger=ledger if ledger is not None else CostLedger(),
        role=role)


class DecideRouteTest(unittest.TestCase):
    def test_reviewer_always_strong(self):
        d = decide_route("reviewer", "t", [])
        self.assertEqual((d.tier, d.reason),
                         (STRONG, "review_always_strong"))

    def test_planner_and_coder_research_is_cheap(self):
        for role in ("planner", "coder", None):
            d = decide_route(role, "fix it", [{"task": "fix it"}])
            self.assertEqual((d.tier, d.reason), (CHEAP, "research"))

    def test_recovery_after_error_or_denial_is_strong(self):
        for obs in ({"error": "boom"}, {"denied": "policy"}):
            d = decide_route("coder", "t",
                             [{"tool": "x", "observation": obs}])
            self.assertEqual((d.tier, d.reason),
                             (STRONG, "recovery_after_failure"))

    def test_successful_observation_stays_cheap(self):
        d = decide_route("coder", "t",
                         [{"tool": "read_file",
                           "observation": {"content": "x"}}])
        self.assertEqual(d.tier, CHEAP)

    def test_revision_round_opens_strong_then_research_cheap(self):
        task = "Task\nThe reviewer BLOCKED your previous attempt"
        self.assertEqual(decide_route("coder", task, [{"task": task}]).reason,
                         "revision_round")
        later = [{"task": task},
                 {"tool": "read_file", "observation": {"content": "x"}}]
        self.assertEqual(decide_route("coder", task, later).tier, CHEAP)

    def test_large_context_is_strong(self):
        d = decide_route("coder", "x" * 100, [], large_context_chars=50)
        self.assertEqual((d.tier, d.reason), (STRONG, "large_context"))

    def test_classify_proposal(self):
        for tool in ("read_file", "search", "index", "git_diff"):
            self.assertEqual(classify_proposal(tool), "research")
        for tool in ("patch_file", "write_file", "apply_patch",
                     "run_command", "finish", "submit_review",
                     "undo_patch", "made_up_tool"):
            self.assertEqual(classify_proposal(tool), "consequential")

    def test_research_tools_mirror_role_read_tools(self):
        self.assertEqual(set(READ_TOOLS), set(RESEARCH_TOOLS))


class PricingTest(unittest.TestCase):
    def test_parse_usd_exact(self):
        self.assertEqual(parse_usd_to_micro("2.50"), 2_500_000)
        self.assertEqual(parse_usd_to_micro("0.000001"), 1)
        self.assertEqual(parse_usd_to_micro("0"), 0)

    def test_parse_usd_rejects_bad_amounts(self):
        for bad in ("-1", "abc", "0.0000001", "inf", ""):
            with self.assertRaises(RoutingError, msg=bad):
                parse_usd_to_micro(bad)

    def test_cost_is_exact_integer_micro(self):
        # 1000 in @ $0.15/1M = 150 micro; 100 out @ $0.60/1M = 60.
        self.assertEqual(CHEAP_PRICE.cost_micro(1000, 100), 210)
        self.assertEqual(STRONG_PRICE.cost_micro(1000, 200), 4500)

    def test_cost_rounds_up_never_free(self):
        price = ModelPrice.from_usd_per_million("0.01", "0.01")
        self.assertEqual(price.cost_micro(1, 0), 1)

    def test_format_usd(self):
        self.assertEqual(format_usd(14_340), "$0.014340")
        self.assertIsNone(format_usd(None))


class RoutedProviderTest(unittest.TestCase):
    def test_cheap_read_accepted_strong_never_called(self):
        p = routed([{"tool": "read_file", "args": {"path": "a.py"}}], [])
        reply = p.next("t", [])
        self.assertEqual(reply.action["tool"], "read_file")
        self.assertEqual((reply.model, reply.tier, reply.cost_micro_usd),
                         ("mock-cheap", CHEAP, 210))
        summary = p.ledger.summary()
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["by_tier"][CHEAP]["calls"], 1)

    def test_cheap_write_proposal_discarded_strong_decides(self):
        cheap_patch = {"tool": "patch_file", "args": {
            "path": "a.py", "old": "x", "new": "HARDCODED"}}
        strong_patch = {"tool": "patch_file", "args": {
            "path": "a.py", "old": "x", "new": "general fix"}}
        p = routed([cheap_patch], [strong_patch])
        reply = p.next("t", [])
        self.assertEqual(reply.action["args"]["new"], "general fix")
        self.assertEqual(reply.tier, STRONG)
        # Both calls charged to the step: tokens and cost.
        self.assertEqual((reply.input_tokens, reply.output_tokens),
                         (2000, 300))
        self.assertEqual(reply.cost_micro_usd, 210 + 4500)
        entries = p.ledger.summary()["entries"]
        self.assertTrue(entries[0]["discarded"])
        self.assertEqual(entries[0]["reason"],
                         "escalated_proposal:patch_file")
        self.assertEqual(entries[1]["escalated_from"], "mock-cheap")

    def test_cheap_finish_and_unknown_tool_escalate(self):
        for tool in ("finish", "submit_review", "teleport"):
            p = routed([{"tool": tool, "args": {}}],
                       [{"tool": "read_file", "args": {"path": "a"}}])
            reply = p.next("t", [])
            self.assertEqual(reply.action["tool"], "read_file", msg=tool)
            self.assertEqual(p.ledger.summary()["discarded_calls"], 1)

    def test_reviewer_never_touches_cheap(self):
        p = routed([{"tool": "read_file", "args": {"path": "a"}}],
                   [{"tool": "submit_review", "args": {
                       "verdict": "approve", "summary": "ok",
                       "findings": []}}], role="reviewer")
        reply = p.next("t", [])
        self.assertEqual(reply.tier, STRONG)
        self.assertEqual(p.ledger.summary()["by_tier"].keys(), {STRONG})

    def test_cheap_error_falls_back_to_strong(self):
        class Boom:
            model = "mock-cheap"
            def next(self, task, history):
                raise RuntimeError("endpoint down")
        p = RoutedProvider(
            Boom(),
            MockProvider([{"tool": "read_file", "args": {"path": "a"}}],
                         model="mock-strong", input_tokens=10,
                         output_tokens=10),
            ModelSpec("mock-cheap", CHEAP, CHEAP_PRICE),
            ModelSpec("mock-strong", STRONG, STRONG_PRICE),
            role="coder")
        reply = p.next("t", [])
        self.assertEqual(reply.route_reason, "cheap_provider_error")
        summary = p.ledger.summary()
        self.assertEqual(summary["failed_calls"], 1)
        self.assertEqual(summary["entries"][0]["error"],
                         "RuntimeError: endpoint down")

    def test_strong_error_never_downgrades(self):
        class Boom:
            model = "mock-strong"
            def next(self, task, history):
                raise RuntimeError("strong down")
        p = RoutedProvider(
            MockProvider([{"tool": "read_file", "args": {"path": "a"}}],
                         model="mock-cheap"),
            Boom(),
            ModelSpec("mock-cheap", CHEAP, CHEAP_PRICE),
            ModelSpec("mock-strong", STRONG, STRONG_PRICE),
            role="reviewer")
        with self.assertRaises(RoutingError):
            p.next("t", [])

    def test_model_mismatch_refused(self):
        with self.assertRaises(RoutingError):
            RoutedProvider(
                MockProvider([], model="other"),
                MockProvider([], model="mock-strong"),
                ModelSpec("mock-cheap", CHEAP, CHEAP_PRICE),
                ModelSpec("mock-strong", STRONG, STRONG_PRICE))

    def test_unpriced_cost_is_unknown_not_zero(self):
        p = routed([{"tool": "read_file", "args": {"path": "a"}}], [],
                   cheap_price=None)
        reply = p.next("t", [])
        self.assertIsNone(reply.cost_micro_usd)
        summary = p.ledger.summary()
        self.assertEqual(summary["unpriced_calls"], 1)
        self.assertEqual(summary["known_cost_micro_usd"], 0)
        self.assertIsNone(summary["estimated_net_savings_micro_usd"])


class CostLedgerTest(unittest.TestCase):
    def test_per_role_model_tier_aggregation_and_savings(self):
        ledger = CostLedger()
        coder = routed(
            [{"tool": "read_file", "args": {"path": "a"}},
             {"tool": "patch_file", "args": {"path": "a", "old": "x",
                                             "new": "y"}}],
            [{"tool": "patch_file", "args": {"path": "a", "old": "x",
                                             "new": "y"}}],
            role="coder", ledger=ledger)
        reviewer = routed(
            [], [{"tool": "submit_review", "args": {
                "verdict": "approve", "summary": "", "findings": []}}],
            role="reviewer", ledger=ledger)
        coder.next("t", [])
        coder.next("t", [])
        reviewer.next("t", [])
        s = ledger.summary()
        self.assertEqual(s["calls"], 4)
        self.assertEqual(s["discarded_calls"], 1)
        self.assertEqual(s["by_role"]["coder"]["known_cost_micro_usd"],
                         210 + 210 + 4500)
        self.assertEqual(s["by_role"]["reviewer"]["known_cost_micro_usd"],
                         4500)
        self.assertEqual(s["by_model"]["mock-cheap"]["calls"], 2)
        self.assertEqual(s["by_tier"][STRONG]["calls"], 2)
        # Accepted cheap read at strong prices: 2500+1000=3500,
        # saved 3290; discarded cheap proposal cost 210 extra.
        self.assertEqual(s["estimated_net_savings_micro_usd"], 3080)

    def test_total_cap_stops_before_next_call(self):
        ledger = CostLedger(total_cap_micro=210)
        p = routed([{"tool": "read_file", "args": {"path": "a"}},
                    {"tool": "read_file", "args": {"path": "a"}}],
                   [], ledger=ledger)
        p.next("t", [])  # spends exactly the cap
        with self.assertRaises(CostBudgetExceeded):
            p.next("t", [])
        self.assertEqual(ledger.summary()["calls"], 1)

    def test_role_cap_only_blocks_that_role(self):
        ledger = CostLedger(role_caps_micro={"coder": 210})
        coder = routed([{"tool": "read_file", "args": {"path": "a"}},
                        {"tool": "read_file", "args": {"path": "a"}}],
                       [], role="coder", ledger=ledger)
        planner = routed([{"tool": "read_file", "args": {"path": "a"}}],
                         [], role="planner", ledger=ledger)
        coder.next("t", [])
        with self.assertRaises(CostBudgetExceeded):
            coder.next("t", [])
        self.assertEqual(planner.next("t", []).tier, CHEAP)

    def test_cap_with_unpriced_model_refused_unless_allowed(self):
        with self.assertRaises(RoutingError):
            routed([], [], ledger=CostLedger(total_cap_micro=1000),
                   cheap_price=None)
        p = routed([{"tool": "read_file", "args": {"path": "a"}}], [],
                   ledger=CostLedger(total_cap_micro=1000,
                                     allow_unpriced=True),
                   cheap_price=None)
        self.assertEqual(p.next("t", []).tier, CHEAP)

    def test_conflicting_strong_prices_refused(self):
        ledger = CostLedger()
        routed([], [], ledger=ledger)
        with self.assertRaises(RoutingError):
            routed([], [], ledger=ledger,
                   strong_price=ModelPrice.from_usd_per_million(
                       "1.00", "1.00"))

    def test_invalid_caps_refused(self):
        with self.assertRaises(RoutingError):
            CostLedger(total_cap_micro=0)
        with self.assertRaises(RoutingError):
            CostLedger(role_caps_micro={"coder": -5})


class IntegrationTest(unittest.TestCase):
    def _workspace(self):
        root = Path(tempfile.mkdtemp(prefix="foundry-route-test-"))
        (root / "calc.py").write_text(
            "def add(a, b):\n    return a - b\n")
        (root / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n")
        return root

    def test_agent_run_ledger_events_and_evidence(self):
        root = self._workspace()
        patch = {"tool": "patch_file", "args": {
            "path": "calc.py", "old": "return a - b",
            "new": "return a + b"}}
        provider = routed(
            [{"tool": "read_file", "args": {"path": "calc.py"}}, patch,
             {"tool": "run_command",
              "args": {"command": "python3 -m unittest -q"}},
             {"tool": "finish", "args": {"summary": "cheap claim"}}],
            [patch,
             {"tool": "run_command",
              "args": {"command": "python3 -m unittest -q"}},
             {"tool": "finish", "args": {"summary": "verified"}}],
            role="coder")
        agent = Agent(root, provider, policy=Policy(mode="auto"),
                      verify_command="python3 -m unittest -q",
                      role="coder")
        result = agent.run("Fix add()")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.evidence["verified"])
        ledger = result.evidence["cost_ledger"]
        self.assertEqual(ledger["calls"], 7)
        self.assertEqual(ledger["discarded_calls"], 3)
        self.assertEqual(ledger["known_cost_micro_usd"], 14_340)
        events = list(EventLog(root / ".foundry" / "session.jsonl").read())
        calls = [e for e in events if e.kind == "model_call"]
        self.assertEqual(len(calls), 7)
        proposed = [e for e in events if e.kind == "action_proposed"]
        self.assertEqual(proposed[1].payload["tier"], STRONG)
        self.assertEqual(proposed[1].payload["route_reason"],
                         "escalated_proposal:patch_file")

    def test_cost_cap_ends_agent_run_cleanly(self):
        root = self._workspace()
        provider = routed(
            [{"tool": "read_file", "args": {"path": "calc.py"}}] * 5,
            [], ledger=CostLedger(total_cap_micro=210), role="coder")
        agent = Agent(root, provider, policy=Policy(mode="auto"),
                      role="coder")
        result = agent.run("read forever")
        self.assertEqual(result.status, "cost_budget_exhausted")
        self.assertIn("cost cap", result.summary)

    def test_team_ledger_shows_per_role_spend(self):
        root = self._workspace()
        plan = json.dumps({"steps": ["fix add"], "files": ["calc.py"],
                           "acceptance": ["add(2,3)==5"], "risks": []})
        patch = {"tool": "patch_file", "args": {
            "path": "calc.py", "old": "return a - b",
            "new": "return a + b"}}
        ledger = CostLedger()
        providers = {
            "planner": routed(
                [{"tool": "read_file", "args": {"path": "calc.py"}},
                 {"tool": "finish", "args": {"summary": plan}}],
                [{"tool": "finish", "args": {"summary": plan}}],
                role="planner", ledger=ledger),
            "coder": routed(
                [patch,
                 {"tool": "run_command",
                  "args": {"command": "python3 -m unittest -q"}},
                 {"tool": "finish", "args": {"summary": "done"}}],
                [patch,
                 {"tool": "run_command",
                  "args": {"command": "python3 -m unittest -q"}},
                 {"tool": "finish", "args": {"summary": "done"}}],
                role="coder", ledger=ledger),
            "reviewer": routed(
                [], [{"tool": "submit_review", "args": {
                    "verdict": "approve", "summary": "general fix",
                    "findings": []}}],
                role="reviewer", ledger=ledger),
        }
        team = Team(root, providers, operator_policy=Policy(mode="auto"),
                    verify_command="python3 -m unittest -q")
        result = team.run("Fix add()")
        self.assertEqual(result.status, "done")
        for role in ("planner", "coder", "reviewer"):
            self.assertGreater(
                result.ledger[role]["known_cost_micro_usd"], 0, msg=role)
        self.assertEqual(result.ledger["reviewer"]["discarded_calls"], 0)
        self.assertEqual(result.ledger["coder"]["discarded_calls"], 3)
        self.assertEqual(result.ledger["planner"]["discarded_calls"], 1)
        cost = result.evidence["cost_ledger"]
        self.assertEqual(set(cost["by_role"]),
                         {"planner", "coder", "reviewer"})
        reviewer_tiers = {e["tier"] for e in cost["entries"]
                          if e["role"] == "reviewer"}
        self.assertEqual(reviewer_tiers, {STRONG})


class CliTest(unittest.TestCase):
    def _run_cli(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(argv)
        return code, out.getvalue()

    def test_routing_rules_and_explain(self):
        code, out = self._run_cli(["routing", "rules"])
        self.assertEqual(code, 0)
        self.assertIn("review_always_strong", out)
        code, out = self._run_cli(
            ["routing", "explain", "--role", "coder",
             "--tool", "patch_file"])
        self.assertEqual(code, 0)
        self.assertIn("cheap (research)", out)
        self.assertIn("discarded", out)

    def test_routing_demo(self):
        code, out = self._run_cli(["routing", "demo"])
        self.assertEqual(code, 0)
        self.assertIn("3 discarded", out)
        self.assertIn("$0.014340", out)
        self.assertIn("estimated net savings", out)


if __name__ == "__main__":
    unittest.main()
