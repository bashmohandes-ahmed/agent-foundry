# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Day 7: persistent memory — store, retrieval, agent integration."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agent_foundry.agent import Agent, Budget
from agent_foundry.cli import main as cli_main
from agent_foundry.memory import MemoryError, MemoryStore, default_store
from agent_foundry.policy import Decision, Policy
from agent_foundry.providers import MockProvider, Reply
from agent_foundry.roles import DEFAULT_ROLES, READ_TOOLS, Team
from agent_foundry.routing import RESEARCH_TOOLS, classify_proposal

CALC_BROKEN = "def add(a, b):\n    return a - b  # bug: subtracts\n"
CALC_TEST = ("import unittest\nfrom calc import add\n\n\n"
             "class T(unittest.TestCase):\n"
             "    def test_add(self):\n"
             "        self.assertEqual(add(2, 3), 5)\n")
VERIFY = "python3 -m unittest -q"


def make_repo(root: Path) -> Path:
    (root / "calc.py").write_text(CALC_BROKEN)
    (root / "test_calc.py").write_text(CALC_TEST)
    return root


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.now = [1_700_000_000.0]
        self.store = MemoryStore(self.root / ".foundry" / "memory.json",
                                 root=self.root,
                                 clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_and_list_roundtrip_persists(self):
        result = self.store.add("fact", "calc.py add returns a + b",
                                tags=["Calc"], files=["calc.py"])
        self.assertTrue(result["created"])
        reopened = MemoryStore(self.store.path, root=self.root)
        entries = reopened.list()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["tags"], ["calc"])
        self.assertEqual(entries[0]["kind"], "fact")

    def test_same_text_reinforces_not_duplicates(self):
        first = self.store.add("fact", "tests run with unittest",
                               tags=["tests"])
        second = self.store.add("fact", "Tests run with unittest",
                                tags=["ci"], files=["test_calc.py"])
        self.assertFalse(second["created"])
        self.assertTrue(second["reinforced"])
        self.assertEqual(first["entry"]["id"], second["entry"]["id"])
        entries = self.store.list()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["reinforcements"], 2)
        self.assertEqual(entries[0]["tags"], ["ci", "tests"])

    def test_same_key_supersedes_old_decision(self):
        old = self.store.add("decision", "use sqlite for storage",
                             key="storage")
        new = self.store.add("decision", "use postgres for storage",
                             key="storage")
        self.assertEqual(new["superseded"], [old["entry"]["id"]])
        active = self.store.list()
        self.assertEqual([e["text"] for e in active],
                         ["use postgres for storage"])
        all_entries = self.store.list(include_superseded=True)
        self.assertEqual(len(all_entries), 2)
        hits = self.store.search("storage database decision")
        self.assertEqual([h["id"] for h in hits],
                         [new["entry"]["id"]])

    def test_secret_content_refused_without_echo(self):
        secret = "api_key = 'sk-1234567890abcdefghij'"
        with self.assertRaises(MemoryError) as ctx:
            self.store.add("fact", f"the {secret} works")
        self.assertNotIn("sk-1234", str(ctx.exception))
        self.assertEqual(self.store.list(), [])

    def test_secret_path_and_escaping_path_refused(self):
        with self.assertRaises(MemoryError):
            self.store.add("fact", "config lives here",
                           files=[".env"])
        with self.assertRaises(MemoryError):
            self.store.add("fact", "outside file",
                           files=["../secret.txt"])

    def test_validation_caps(self):
        with self.assertRaises(MemoryError):
            self.store.add("journal", "some text here")
        with self.assertRaises(MemoryError):
            self.store.add("fact", "x" * 1001)
        with self.assertRaises(MemoryError):
            self.store.add("fact", "ok text",
                           tags=[f"t{i}" for i in range(13)])

    def test_pruning_is_deterministic_and_bounded(self):
        store = MemoryStore(self.root / "m.json", root=self.root,
                            max_entries=3, clock=lambda: self.now[0])
        ids = []
        for i in range(5):
            self.now[0] += 10
            ids.append(store.add("fact", f"unique fact number {i}")
                       ["entry"]["id"])
        self.assertEqual(store.stats()["entries"], 3)
        remaining = {e["id"] for e in store.list()}
        self.assertIn(ids[-1], remaining)      # newest kept
        self.assertNotIn(ids[0], remaining)    # oldest pruned

    def test_corrupt_store_quarantined_not_overwritten(self):
        self.store.path.parent.mkdir(parents=True)
        self.store.path.write_text("{not json")
        self.assertEqual(self.store.list(), [])
        self.assertIsNotNone(self.store.recovered_from_corrupt)
        quarantined = Path(self.store.recovered_from_corrupt)
        self.assertTrue(quarantined.is_file())
        self.assertEqual(quarantined.read_text(), "{not json")
        self.store.add("fact", "fresh start works")
        self.assertEqual(len(self.store.list()), 1)

    def test_forget_by_unique_prefix_and_ambiguous(self):
        a = self.store.add("fact", "alpha fact about calc")
        self.store.add("fact", "beta fact about calc")
        with self.assertRaises(MemoryError):
            self.store.forget("m-")            # matches both entries
        gone = self.store.forget(a["entry"]["id"][:8])
        self.assertEqual(gone["id"], a["entry"]["id"])
        with self.assertRaises(MemoryError):
            self.store.forget("m-doesnotexist")

    def test_stats_by_kind(self):
        self.store.add("fact", "a fact about calc")
        self.store.add("lesson", "a lesson about calc failures")
        stats = self.store.stats()
        self.assertEqual(stats["by_kind"]["fact"], 1)
        self.assertEqual(stats["by_kind"]["lesson"], 1)
        self.assertEqual(stats["active"], 2)


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(Path(self.tmp.name))
        self.now = [1_700_000_000.0]
        self.store = MemoryStore(self.root / ".foundry" / "memory.json",
                                 root=self.root,
                                 clock=lambda: self.now[0])
        self.store.add("fact", "calc.py add() must return a + b",
                       tags=["calc"], files=["calc.py"])
        self.store.add("fact", "invoice PDF uses reportlab templates",
                       tags=["billing"], files=["billing.py"])
        self.store.add("lesson",
                       "calc tests failed when add hardcoded 5",
                       tags=["calc"], files=["test_calc.py"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_relevant_first_irrelevant_excluded(self):
        hits = self.store.search("fix calc add failing tests")
        self.assertTrue(hits)
        self.assertNotIn("invoice", hits[0]["text"])
        self.assertTrue(all("invoice" not in h["text"] for h in hits))
        self.assertTrue(hits[0]["reasons"])

    def test_lesson_boosted_for_failure_task(self):
        hits = self.store.search("calc failure regression")
        lesson = next(h for h in hits if h["kind"] == "lesson")
        self.assertIn("lesson-for-failure-task", lesson["reasons"])

    def test_no_relevance_no_hits_despite_recency(self):
        self.assertEqual(self.store.search("kubernetes ingress"), [])

    def test_item_and_token_caps(self):
        for i in range(10):
            self.store.add("fact", f"calc detail number {i} " + "x" * 80)
        hits = self.store.search("calc", max_items=3)
        self.assertEqual(len(hits), 3)
        hits = self.store.search("calc", max_items=8, max_tokens=200)
        total = sum(len(json.dumps(h)) // 4 for h in hits)
        self.assertLessEqual(total, 260)   # truncation slack

    def test_stale_file_flagged_and_downranked(self):
        self.store.add("fact", "ghost.py handles calc routing",
                       files=["ghost.py"])
        hits = self.store.search("calc routing ghost")
        ghost = next(h for h in hits if "ghost" in h["text"])
        self.assertEqual(ghost["stale_files"], ["ghost.py"])
        self.assertIn("stale-file-downranked", ghost["reasons"])

    def test_search_touches_use_count_unless_disabled(self):
        self.store.search("calc add", touch=False)
        self.assertTrue(all(e["use_count"] == 0
                            for e in self.store.list()))
        self.store.search("calc add")
        self.assertTrue(any(e["use_count"] == 1
                            for e in self.store.list()))

    def test_kind_filter(self):
        hits = self.store.search("calc", kinds=["lesson"])
        self.assertTrue(hits)
        self.assertTrue(all(h["kind"] == "lesson" for h in hits))
        with self.assertRaises(MemoryError):
            self.store.search("calc", kinds=["journal"])


class PolicyRoleRoutingTests(unittest.TestCase):
    def test_recall_is_read_remember_is_write_gated(self):
        observe = Policy(mode="observe")
        self.assertIs(observe.classify("recall_memory", {}).decision,
                      Decision.ALLOW)
        self.assertIs(observe.classify(
            "remember", {"kind": "fact", "text": "x y z"}).decision,
            Decision.DENY)
        auto = Policy(mode="auto")
        self.assertIs(auto.classify(
            "remember", {"kind": "fact", "text": "x y z"}).decision,
            Decision.ALLOW)

    def test_remember_secret_denied_by_policy(self):
        verdict = Policy(mode="auto").classify(
            "remember",
            {"kind": "fact",
             "text": "password = 'hunter2hunter2'"})
        self.assertIs(verdict.decision, Decision.DENY)
        self.assertNotIn("hunter2", verdict.reason)

    def test_roles_recall_all_remember_coder_only(self):
        for spec in DEFAULT_ROLES.values():
            self.assertIn("recall_memory", spec.tools)
        self.assertIn("remember", DEFAULT_ROLES["coder"].tools)
        self.assertNotIn("remember", DEFAULT_ROLES["planner"].tools)
        self.assertNotIn("remember", DEFAULT_ROLES["reviewer"].tools)

    def test_routing_recall_research_remember_consequential(self):
        self.assertEqual(classify_proposal("recall_memory"),
                         "research")
        self.assertEqual(classify_proposal("remember"),
                         "consequential")
        self.assertEqual(set(READ_TOOLS), set(RESEARCH_TOOLS))


class MemoryAwareProvider:
    name = "memory-aware"

    def __init__(self):
        self._queue = None

    def next(self, task, history):
        if self._queue is None:
            blob = json.dumps(history, default=str)
            patch = {"tool": "patch_file", "args": {
                "path": "calc.py",
                "old": "return a - b  # bug: subtracts",
                "new": "return a + b"}}
            verify = {"tool": "run_command",
                      "args": {"command": VERIFY}}
            finish = {"tool": "finish",
                      "args": {"summary": "add() adds; verified"}}
            if "return a + b" in blob and "memory" in blob:
                self._queue = [patch, verify, finish]
            else:
                self._queue = [
                    {"tool": "read_file", "args": {"path": "calc.py"}},
                    {"tool": "remember", "args": {
                        "kind": "fact",
                        "text": "calc.py add() must return a + b; "
                                "verify with python3 -m unittest -q",
                        "tags": ["calc"], "files": ["calc.py"]}},
                    patch, verify, finish]
        return Reply(self._queue.pop(0), input_tokens=100,
                     output_tokens=32, model=self.name)


class AgentIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def run_agent(self, provider, **kwargs):
        return Agent(self.root, provider, policy=Policy(mode="auto"),
                     verify_command=VERIFY, **kwargs).run(
                         "Fix add() in calc.py so the tests pass")

    def test_second_run_fewer_steps_using_memory(self):
        first = self.run_agent(MemoryAwareProvider())
        self.assertEqual(first.status, "done")
        (self.root / "calc.py").write_text(CALC_BROKEN)
        second = self.run_agent(MemoryAwareProvider())
        self.assertEqual(second.status, "done")
        self.assertTrue(second.evidence["verified"])
        self.assertLess(second.steps, first.steps)
        self.assertTrue(second.evidence["memory"]["retrieved"])
        self.assertIn("memory_retrieved",
                      second.evidence["session"]["kinds"])

    def test_verified_outcome_recorded_as_fact(self):
        result = self.run_agent(MockProvider([
            {"tool": "patch_file", "args": {
                "path": "calc.py",
                "old": "return a - b  # bug: subtracts",
                "new": "return a + b"}},
            {"tool": "run_command", "args": {"command": VERIFY}},
            {"tool": "finish", "args": {"summary": "fixed"}},
        ]))
        self.assertEqual(result.status, "done")
        store = MemoryStore(self.root / ".foundry" / "memory.json",
                            root=self.root)
        facts = store.list(kind="fact")
        self.assertTrue(any("Verified outcome" in f["text"]
                            for f in facts))
        # Non-git workspace: no bogus changed-file names recorded.
        self.assertTrue(all(
            not f["files"] or all("/" not in x or x.endswith(".py")
                                  for x in f["files"])
            for f in facts))

    def test_failed_run_recorded_as_lesson(self):
        agent = Agent(self.root, MockProvider([
            {"tool": "read_file", "args": {"path": "calc.py"}},
            {"tool": "read_file", "args": {"path": "missing.py"}},
        ]), policy=Policy(mode="auto"),
            budget=Budget(max_steps=2), verify_command=VERIFY)
        result = agent.run("Fix add() in calc.py")
        self.assertEqual(result.status, "budget_exhausted")
        store = MemoryStore(self.root / ".foundry" / "memory.json",
                            root=self.root)
        lessons = store.list(kind="lesson")
        self.assertTrue(any("budget_exhausted" in e["text"]
                            for e in lessons))

    def test_memory_disabled_stores_and_retrieves_nothing(self):
        result = self.run_agent(MemoryAwareProvider(), memory=False)
        self.assertEqual(result.status, "done")
        self.assertFalse(result.evidence["memory"]["enabled"])
        self.assertFalse(
            (self.root / ".foundry" / "memory.json").exists())

    def test_recall_tool_returns_hints(self):
        store = default_store(self.root)
        store.add("decision", "calc uses integer arithmetic only",
                  tags=["calc"], files=["calc.py"])
        seen = {}

        class Probe:
            name = "probe"

            def __init__(self):
                self.script = [
                    {"tool": "recall_memory",
                     "args": {"query": "calc arithmetic"}},
                    {"tool": "finish", "args": {"summary": "ok"}}]

            def next(self, task, history):
                seen["history"] = json.dumps(history, default=str)
                return Reply(self.script.pop(0), input_tokens=10,
                             output_tokens=10, model="probe")

        Agent(self.root, Probe(), policy=Policy(mode="auto")).run(
            "inspect calc arithmetic")
        self.assertIn("integer arithmetic", seen["history"])

    def test_worktree_memory_lives_in_main_repo(self):
        main = Path(self.tmp.name) / "main"
        main.mkdir()
        store = default_store(
            self.root, {"repo": str(main), "id": "x"})
        self.assertEqual(store.path,
                         main / ".foundry" / "memory.json")

    def test_team_block_becomes_lesson(self):
        plan = json.dumps({
            "steps": ["fix add"], "files": ["calc.py"],
            "acceptance": ["add(2,3)==5"], "risks": []})
        providers = {
            "planner": MockProvider([
                {"tool": "finish", "args": {"summary": plan}}]),
            "coder": MockProvider([
                {"tool": "patch_file", "args": {
                    "path": "calc.py",
                    "old": "return a - b  # bug: subtracts",
                    "new": "return 5"}},
                {"tool": "run_command", "args": {"command": VERIFY}},
                {"tool": "finish", "args": {"summary": "done"}},
            ]),
            "reviewer": MockProvider([
                {"tool": "submit_review", "args": {
                    "verdict": "block", "summary": "hardcoded",
                    "findings": [{"severity": "blocking",
                                  "file": "calc.py",
                                  "message": "return 5 hardcodes "
                                             "the test"}]}},
            ]),
        }
        team = Team(self.root, providers,
                    operator_policy=Policy(mode="auto"),
                    verify_command=VERIFY, max_revisions=0)
        result = team.run("Fix add() in calc.py so tests pass")
        self.assertEqual(result.status, "blocked_by_reviewer")
        store = MemoryStore(self.root / ".foundry" / "memory.json",
                            root=self.root)
        lessons = store.list(kind="lesson")
        self.assertTrue(any("hardcodes" in e["text"]
                            for e in lessons))
        self.assertTrue(result.evidence["memory"]["enabled"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(list(argv))
        return code, out.getvalue()

    def test_cli_add_search_list_forget_stats(self):
        code, out = self.cli(
            "memory", "add", "calc verify is unittest",
            "--path", str(self.root), "--tag", "calc",
            "--file", "calc.py")
        self.assertEqual(code, 0)
        self.assertIn("stored m-", out)
        code, out = self.cli("memory", "search", "calc unittest",
                             "--path", str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("calc verify is unittest", out)
        code, out = self.cli("memory", "stats",
                             "--path", str(self.root))
        self.assertEqual(json.loads(out)["active"], 1)
        entry_id = MemoryStore(
            self.root / ".foundry" / "memory.json").list()[0]["id"]
        code, out = self.cli("memory", "forget", entry_id,
                             "--path", str(self.root))
        self.assertEqual(code, 0)
        code, out = self.cli("memory", "list",
                             "--path", str(self.root))
        self.assertIn("no memory", out)

    def test_cli_demo_second_run_fewer_steps(self):
        code, out = self.cli("memory", "demo")
        self.assertEqual(code, 0)
        self.assertIn("steps saved:", out)


if __name__ == "__main__":
    unittest.main()
