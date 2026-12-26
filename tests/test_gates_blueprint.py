# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
import sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from agent_foundry.blueprint import execute_blueprint, marketplace_blueprint, scaffold
from agent_foundry.events import EventLog
from agent_foundry.gates import GATES, GateContext, run_gates

BRIEF = "Build the thing completely and verify it before production."
ACC = ["works", "tested"]


def good_project(root: Path) -> Path:
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs/ARCHITECTURE.md").write_text("# Architecture\n" + "design " * 60)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_app.py").write_text(
        "import unittest\nfrom app import add\nclass T(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n")
    (root / "README.md").write_text("# App\n" + "readme " * 30)
    (root / "CHANGELOG.md").write_text("# Changelog\n" + "entry " * 30)
    (root / "LICENSE").write_text("Proprietary. " + "x" * 80)
    (root / "pyproject.toml").write_text('[project]\nname="app"\nversion="0.1.0"\n')
    return root


def ctx(root):
    return GateContext(root=root, brief=BRIEF, acceptance=ACC)


class TestGates(unittest.TestCase):
    def test_seven_distinct_gates(self):
        self.assertEqual(len(GATES), 7)
        self.assertEqual(len({g.id for g in GATES}), 7)
        self.assertEqual(len({g.role for g in GATES}), 7)

    def test_pass_all_production_ready_and_logged(self):
        with tempfile.TemporaryDirectory() as d:
            root = good_project(Path(d))
            v = run_gates(ctx(root))
            self.assertTrue(v.production_ready, v.summary())
            self.assertEqual([r.gate for r in v.results],
                             [g.id for g in GATES])
            ok, _ = EventLog(root / ".foundry/session.jsonl").verify()
            self.assertTrue(ok)

    def test_each_failure_blocks_production(self):
        sabotage = {
            "requirements": lambda r: None,
            "architecture": lambda r: (r / "docs/ARCHITECTURE.md").unlink(),
            "correctness": lambda r: (r / "app.py").write_text(
                "def add(a,b):\n    return a+b  # TODO fix\n"),
            "tests": lambda r: (r / "test_app.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_x(self):\n        self.assertEqual(1, 2)\n"),
            "security": lambda r: (r / "app.py").write_text(
                "api_key = 'sk-live-1234567890'\ndef add(a,b):\n    return a+b\n"),
            "reliability": lambda r: (r / "app.py").write_text(
                "def add(a,b):\n    try:\n        return a+b\n"
                "    except:\n        return 0\n"),
            "release": lambda r: (r / "CHANGELOG.md").unlink(),
        }
        for gate_id, break_it in sabotage.items():
            with tempfile.TemporaryDirectory() as d:
                root = good_project(Path(d))
                break_it(root)
                c = ctx(root)
                if gate_id == "requirements":
                    c.acceptance = []
                v = run_gates(c)
                self.assertFalse(v.production_ready, gate_id)
                self.assertEqual(v.results[-1].gate, gate_id)
                self.assertTrue(v.results[-1].findings)

    def test_retry_loop_fixer_recovers(self):
        with tempfile.TemporaryDirectory() as d:
            root = good_project(Path(d))
            (root / "CHANGELOG.md").unlink()
            def fixer(result):
                (root / "CHANGELOG.md").write_text("# Changelog\n" + "e " * 40)
                return True
            v = run_gates(ctx(root), fixer=fixer)
            self.assertTrue(v.production_ready)
            self.assertEqual(v.attempts, 2)

    def test_retry_exhaustion_is_production_no(self):
        with tempfile.TemporaryDirectory() as d:
            root = good_project(Path(d))
            (root / "CHANGELOG.md").unlink()
            v = run_gates(ctx(root), fixer=lambda r: True, max_retries=1)
            self.assertFalse(v.production_ready)


class TestBlueprint(unittest.TestCase):
    def test_marketplace_blueprint_shape(self):
        bp = marketplace_blueprint()
        tasks = [t for m in bp.milestones for t in m.tasks]
        self.assertEqual(len(bp.milestones), 5)
        self.assertGreaterEqual(len(tasks), 10)
        self.assertTrue(all(t.acceptance and t.role for t in tasks))
        ids = {t.id for t in tasks}
        for needed in ("catalog", "search", "ranking", "reviews",
                       "privacy", "accounts", "payments", "admin",
                       "api", "data-model", "deployment"):
            self.assertIn(needed, ids)

    def test_execute_scaffold_demo_passes_gates(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "build"
            report = execute_blueprint(marketplace_blueprint(), root)
            self.assertTrue(report.production_ready,
                            report.verdict.summary())
            self.assertEqual(len(report.milestones), 5)
            self.assertTrue((root / "plan.json").exists())
            ok, _ = EventLog(root / ".foundry/session.jsonl").verify()
            self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
