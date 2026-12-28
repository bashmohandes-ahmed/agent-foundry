# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_foundry.agent import Agent
from agent_foundry.policy import Decision, Policy
from agent_foundry.providers import MockProvider
from agent_foundry.test_intel import (
    assess_runs, discover_stacks, flaky_from_history, git_changed_files,
    is_test_file, load_history, parse_test_outcomes, record_history,
    run_test_plan, select_affected, targeted_command,
)


def tmp_ws(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp())
    for name, content in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return root


def python_fixture() -> Path:
    """calc <- util; test_other is deliberately broken and unrelated."""
    return tmp_ws({
        "pyproject.toml": "[project]\nname='x'\n",
        "calc.py": "def add(a, b):\n    return a + b\n",
        "util.py": "from calc import add\n\ndef add2(a):\n    return add(a, 2)\n",
        "other.py": "VALUE = 1\n",
        "lonely.py": "VALUE = 2\n",
        "tests/test_calc.py":
            "import unittest\nfrom calc import add\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        "tests/test_util.py":
            "import unittest\nfrom util import add2\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add2(self):\n        self.assertEqual(add2(3), 5)\n",
        "tests/test_other.py":
            "import unittest\nfrom other import VALUE\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_value(self):\n        self.assertEqual(VALUE, 999)\n",
    })


class TestDiscovery(unittest.TestCase):
    def test_python_unittest_vs_pytest(self):
        root = python_fixture()
        plan = discover_stacks(root)[0]
        self.assertEqual(plan.stack, "python")
        self.assertEqual(plan.runner, "unittest")
        self.assertIn("discover -s tests", plan.command)

        root2 = tmp_ws({"pyproject.toml": "[tool.pytest.ini_options]\n",
                        "tests/test_a.py": "def test_a():\n    pass\n"})
        plan2 = discover_stacks(root2)[0]
        self.assertEqual(plan2.runner, "pytest")
        self.assertEqual(plan2.command, "python3 -m pytest -q")
        self.assertTrue(any("pytest" in e for e in plan2.evidence))

        root3 = tmp_ws({"conftest.py": "", "test_a.py": "def test_a():\n    pass\n"})
        self.assertEqual(discover_stacks(root3)[0].runner, "pytest")

    def test_node_script_package_manager_and_runner(self):
        root = tmp_ws({
            "package.json": json.dumps({
                "packageManager": "pnpm@9.0.0",
                "scripts": {"test": "jest"},
                "devDependencies": {"jest": "^29"}}),
            "pnpm-lock.yaml": ""})
        plan = discover_stacks(root)[0]
        self.assertEqual((plan.stack, plan.command, plan.runner),
                         ("node", "pnpm test", "jest"))
        self.assertTrue(plan.targeted)

    def test_node_placeholder_script_is_not_a_test_command(self):
        root = tmp_ws({"package.json": json.dumps(
            {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}})})
        self.assertEqual(discover_stacks(root), [])

    def test_other_stacks(self):
        cases = [
            ({"go.mod": "module x\n"}, "go", "go test ./..."),
            ({"Cargo.toml": "[package]\n"}, "rust", "cargo test"),
            ({"pom.xml": "<project/>"}, "java-maven", "mvn test"),
            ({"build.gradle": "", "gradlew": ""}, "java-gradle", "./gradlew test"),
            ({"build.gradle.kts": ""}, "java-gradle", "gradle test"),
            ({"app.csproj": "<Project/>"}, "dotnet", "dotnet test"),
            ({"Gemfile": "", "spec/a_spec.rb": ""}, "ruby", "bundle exec rspec"),
            ({"phpunit.xml": "<phpunit/>"}, "php", "vendor/bin/phpunit"),
            ({"Makefile": "test:\n\t./run.sh\n"}, "make", "make test"),
        ]
        for files, stack, command in cases:
            with self.subTest(stack=stack):
                plans = discover_stacks(tmp_ws(files))
                self.assertEqual(plans[0].stack, stack)
                self.assertEqual(plans[0].command, command)

    def test_make_is_fallback_not_primary(self):
        root = tmp_ws({"pyproject.toml": "[project]\nname='x'\n",
                       "Makefile": "test:\n\t./run.sh\n",
                       "tests/test_a.py": "import unittest\n"})
        plans = discover_stacks(root)
        self.assertEqual([p.stack for p in plans], ["python", "make"])

    def test_no_evidence_no_plan(self):
        self.assertEqual(discover_stacks(tmp_ws({"README.md": "hi"})), [])


class TestSelection(unittest.TestCase):
    def test_affected_via_import_graph_transitive(self):
        sel = select_affected(python_fixture(), ["calc.py"])
        paths = [s["path"] for s in sel["selected"]]
        self.assertEqual(paths, ["tests/test_calc.py", "tests/test_util.py"])
        self.assertFalse(sel["escalate_full"])
        self.assertTrue(sel["targeted"])
        reasons = {s["path"]: " ".join(s["reasons"]) for s in sel["selected"]}
        self.assertIn("directly", reasons["tests/test_calc.py"])
        self.assertIn("transitively", reasons["tests/test_util.py"])
        self.assertIn("util.py", reasons["tests/test_util.py"])

    def test_changed_test_selects_itself_only(self):
        sel = select_affected(python_fixture(), ["tests/test_other.py"])
        self.assertEqual([s["path"] for s in sel["selected"]],
                         ["tests/test_other.py"])

    def test_config_change_escalates_to_full(self):
        sel = select_affected(python_fixture(), ["pyproject.toml"])
        self.assertTrue(sel["escalate_full"])
        self.assertEqual(sel["selected_count"], 3)
        self.assertFalse(sel["targeted"])

    def test_uncovered_code_escalates_instead_of_skipping(self):
        sel = select_affected(python_fixture(), ["lonely.py"])
        self.assertTrue(sel["escalate_full"])
        self.assertIn("lonely.py", " ".join(sel["escalation_reasons"]))

    def test_deleted_module_escalates(self):
        sel = select_affected(python_fixture(), ["gone.py"])
        self.assertTrue(sel["escalate_full"])

    def test_docs_only_selects_nothing(self):
        root = python_fixture()
        (root / "README.md").write_text("docs")
        sel = select_affected(root, ["README.md"])
        self.assertEqual(sel["selected_count"], 0)
        self.assertFalse(sel["escalate_full"])
        self.assertIsNone(sel["command"])

    def test_naming_convention_without_import(self):
        root = tmp_ws({
            "pyproject.toml": "[project]\nname='x'\n",
            "widget.py": "X = 1\n",
            "tests/test_widget.py": "import unittest\n"
                                    "class T(unittest.TestCase):\n"
                                    "    def test_x(self):\n        pass\n",
            "tests/test_unrelated.py": "import unittest\n"})
        sel = select_affected(root, ["widget.py"])
        self.assertEqual([s["path"] for s in sel["selected"]],
                         ["tests/test_widget.py"])
        self.assertIn("naming convention",
                      sel["selected"][0]["reasons"][0])

    def test_js_import_graph(self):
        root = tmp_ws({
            "package.json": json.dumps(
                {"scripts": {"test": "vitest run"},
                 "devDependencies": {"vitest": "^1"}}),
            "src/math.ts": "export const add = (a, b) => a + b;\n",
            "src/app.ts": "import { add } from './math';\nexport const x = add(1, 2);\n",
            "src/other.ts": "export const y = 1;\n",
            "src/math.test.ts": "import { add } from './math';\n",
            "src/app.test.ts": "import { x } from './app';\n",
            "src/other.test.ts": "import { y } from './other';\n"})
        sel = select_affected(root, ["src/math.ts"])
        self.assertEqual([s["path"] for s in sel["selected"]],
                         ["src/app.test.ts", "src/math.test.ts"])
        self.assertTrue(sel["command"].startswith("npx vitest run"))

    def test_go_package_rule(self):
        root = tmp_ws({
            "go.mod": "module x\n",
            "pkg/a.go": "package pkg\n",
            "pkg/a_test.go": "package pkg\n",
            "pkg/b_test.go": "package pkg\n",
            "other/c_test.go": "package other\n"})
        sel = select_affected(root, ["pkg/a.go"])
        self.assertEqual([s["path"] for s in sel["selected"]],
                         ["pkg/a_test.go", "pkg/b_test.go"])
        self.assertEqual(sel["command"], "go test ./pkg")

    def test_source_module_named_test_is_not_a_test(self):
        # Regression: src/pkg/test_intel.py matches the test_*.py name
        # pattern but is source code; only real tests may be selected.
        root = tmp_ws({
            "pyproject.toml": "[project]\nname='x'\n",
            "src/pkg/__init__.py": "",
            "src/pkg/test_intel.py": "def analyse():\n    return 1\n",
            "tests/test_analyse.py":
                "import unittest\nfrom pkg.test_intel import analyse\n"
                "class T(unittest.TestCase):\n"
                "    def test_it(self):\n"
                "        self.assertEqual(analyse(), 1)\n"})
        sel = select_affected(root, ["src/pkg/test_intel.py"])
        self.assertEqual(sel["all_tests_count"], 1)
        self.assertEqual([s["path"] for s in sel["selected"]],
                         ["tests/test_analyse.py"])
        self.assertFalse(sel["escalate_full"])

    def test_is_test_file_patterns(self):
        for path in ("test_a.py", "a_test.py", "a.test.ts", "a.spec.js",
                     "a_test.go", "tests/it.rs", "src/test/FooTest.java",
                     "FooTests.cs", "a_spec.rb", "FooTest.php"):
            self.assertTrue(is_test_file(path), path)
        for path in ("a.py", "conftest.py", "tests/helper.py", "src/main.rs"):
            self.assertFalse(is_test_file(path), path)


class TestTargetedCommands(unittest.TestCase):
    def test_unittest_package_module_vs_discover(self):
        root = tmp_ws({"pyproject.toml": "[project]\nname='x'\n",
                       "tests/__init__.py": "",
                       "tests/test_a.py": "import unittest\n"})
        plan = discover_stacks(root)[0]
        cmd, targeted, _ = targeted_command(plan, root, ["tests/test_a.py"])
        self.assertTrue(targeted)
        self.assertIn("-m unittest tests.test_a", cmd)

        root2 = python_fixture()
        plan2 = discover_stacks(root2)[0]
        cmd2, _, _ = targeted_command(plan2, root2, ["tests/test_calc.py"])
        self.assertIn("discover -s tests -p test_calc.py", cmd2)

    def test_cargo_unit_tests_fall_back_to_full_honestly(self):
        root = tmp_ws({"Cargo.toml": "[package]\n",
                       "src/lib.rs": "", "tests/it.rs": ""})
        plan = discover_stacks(root)[0]
        cmd, targeted, note = targeted_command(plan, root, ["tests/it.rs"])
        self.assertEqual((cmd, targeted), ("cargo test --test it", True))
        cmd, targeted, note = targeted_command(
            plan, root, ["tests/it.rs", "src/unit_test.rs"])
        self.assertEqual((cmd, targeted), ("cargo test", False))
        self.assertIn("cannot be targeted", note)


class TestFlaky(unittest.TestCase):
    def test_parse_outcomes_all_runners(self):
        out = parse_test_outcomes(
            "test_add (test_calc.T) ... ok\n"
            "test_sub (test_calc.T) ... FAIL\n"
            "tests/test_x.py::test_y PASSED [ 50%]\n"
            "tests/test_x.py::test_z FAILED [100%]\n"
            "--- PASS: TestGo (0.00s)\n--- FAIL: TestBad (0.01s)\n"
            "PASS src/a.test.ts\nFAIL src/b.test.ts\n")
        self.assertEqual(out["test_calc.T.test_add"], "pass")
        self.assertEqual(out["test_calc.T.test_sub"], "fail")
        self.assertEqual(out["tests/test_x.py::test_y"], "pass")
        self.assertEqual(out["TestBad"], "fail")
        self.assertEqual(out["src/b.test.ts"], "fail")

    def test_fail_then_pass_is_flaky_never_verified(self):
        runs = [{"exit_code": 1, "outcomes": {"t": "fail"}},
                {"exit_code": 0, "outcomes": {"t": "pass"}}]
        verdict = assess_runs(runs)
        self.assertEqual(verdict["status"], "flaky")
        self.assertFalse(verdict["counts_as_verified"])
        self.assertEqual(verdict["flaky_tests"], ["t"])

    def test_stable_verdicts(self):
        self.assertEqual(assess_runs(
            [{"exit_code": 0, "outcomes": {"t": "pass"}}] * 3)["status"],
            "stable_pass")
        verdict = assess_runs(
            [{"exit_code": 1, "outcomes": {"t": "fail"}}] * 2)
        self.assertEqual(verdict["status"], "stable_fail")
        self.assertFalse(verdict["counts_as_verified"])

    def test_real_flaky_fixture_detected_and_recorded(self):
        root = tmp_ws({
            "pyproject.toml": "[project]\nname='x'\n",
            "tests/test_flake.py":
                "import unittest\nfrom pathlib import Path\n"
                "class T(unittest.TestCase):\n"
                "    def test_sometimes(self):\n"
                "        p = Path('flake_counter.txt')\n"
                "        n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "        p.write_text(str(n))\n"
                "        self.assertEqual(n % 2, 0)\n"})
        report = run_test_plan(root, changed=["tests/test_flake.py"],
                               repeats=2)
        self.assertEqual(report["assessment"]["status"], "flaky")
        self.assertEqual(report["assessment"]["exit_codes"], [1, 0])
        self.assertFalse(report["assessment"]["counts_as_verified"])
        self.assertTrue(report["assessment"]["flaky_tests"])
        history = load_history(root)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "flaky")
        report2 = flaky_from_history(history)
        self.assertEqual(len(report2["flaky_tests"]), 1)

    def test_repeats_use_verbose_so_flakes_are_named(self):
        seen = []
        def fake_runner(command, cwd, timeout=300):
            seen.append(command)
            code = 1 if len(seen) == 1 else 0
            verdict = "FAIL" if code else "ok"
            return {"exit_code": code, "duration_s": 0.01,
                    "output": f"test_add (test_calc.T) ... {verdict}\n"}
        report = run_test_plan(python_fixture(), changed=["calc.py"],
                               repeats=2, runner=fake_runner)
        self.assertTrue(all(" -v" in c and " -q" not in c for c in seen))
        self.assertEqual(report["assessment"]["status"], "flaky")
        self.assertEqual(report["assessment"]["flaky_tests"],
                         ["test_calc.T.test_add"])

    def test_history_is_capped(self):
        root = tmp_ws({})
        for i in range(205):
            record_history(root, {"status": "stable_pass", "i": i})
        history = load_history(root)
        self.assertEqual(len(history), 200)
        self.assertEqual(history[-1]["i"], 204)


class TestRunAffected(unittest.TestCase):
    def test_affected_run_passes_despite_broken_unrelated_test(self):
        # The proof: test_other is broken, but changing calc.py must
        # not run it, and the affected subset passes for real.
        report = run_test_plan(python_fixture(), changed=["calc.py"])
        self.assertEqual(report["assessment"]["status"], "stable_pass")
        self.assertTrue(report["selection"]["targeted"])
        self.assertEqual(report["selection"]["selected_count"], 2)
        self.assertEqual(report["selection"]["all_tests_count"], 3)

    def test_affected_run_reports_real_failure(self):
        report = run_test_plan(python_fixture(), changed=["other.py"])
        self.assertEqual(report["assessment"]["status"], "stable_fail")

    def test_full_run_catches_broken_test(self):
        report = run_test_plan(python_fixture(), full=True)
        self.assertEqual(report["assessment"]["status"], "stable_fail")
        self.assertTrue(report["selection"]["escalate_full"])

    def test_nothing_to_run_is_not_verified(self):
        report = run_test_plan(tmp_ws({"README.md": "hi"}),
                               changed=["README.md"])
        self.assertEqual(report["assessment"]["status"], "nothing_to_run")
        self.assertFalse(report["assessment"]["counts_as_verified"])

    def test_git_changed_files(self):
        root = tmp_ws({"a.py": "x = 1\n"})
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / ".foundry").mkdir()
        (root / ".foundry" / "session.jsonl").write_text("{}")
        changed = git_changed_files(root)
        self.assertIn("a.py", changed)
        self.assertFalse(any(c.startswith(".foundry") for c in changed))


class TestPolicyAndAgent(unittest.TestCase):
    def test_policy_gates(self):
        observe = Policy(mode="observe")
        self.assertIs(observe.classify("discover_tests", {}).decision,
                      Decision.ALLOW)
        self.assertIs(observe.classify(
            "affected_tests", {"changed": ["calc.py"]}).decision,
            Decision.ALLOW)
        self.assertIs(observe.classify(
            "run_tests", {"changed": ["calc.py"]}).decision, Decision.DENY)
        auto = Policy(mode="auto")
        self.assertIs(auto.classify(
            "run_tests", {"changed": ["calc.py"], "repeats": 3}).decision,
            Decision.ALLOW)
        for bad in ({"repeats": 0}, {"repeats": 99},
                    {"changed": [".env"]}, {"changed": ["../x.py"]}):
            self.assertIs(auto.classify("run_tests", bad).decision,
                          Decision.DENY, bad)
        self.assertIs(auto.classify(
            "affected_tests", {"changed": [".env"]}).decision, Decision.DENY)

    def test_agent_tools_and_gate_not_weakened(self):
        root = tmp_ws({
            "pyproject.toml": "[project]\nname='x'\n",
            "calc.py": "def add(a, b):\n    return a + b\n",
            "tests/test_calc.py":
                "import unittest\nfrom calc import add\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n"})
        verify = "python3 -m unittest discover -s tests -q"
        script = [
            {"tool": "discover_tests", "args": {}},
            {"tool": "affected_tests", "args": {"changed": ["calc.py"]}},
            {"tool": "run_tests", "args": {"changed": ["calc.py"]}},
            # Affected pass must NOT satisfy the verification gate:
            {"tool": "finish", "args": {"summary": "early"}},
            {"tool": "run_command", "args": {"command": verify}},
            {"tool": "finish", "args": {"summary": "verified"}},
        ]
        agent = Agent(root, MockProvider(script), policy=Policy(mode="auto"),
                      verify_command=verify)
        result = agent.run("check calc")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.evidence["verified"])
        intel = result.evidence["test_intelligence"]
        self.assertEqual(intel["status"], "stable_pass")
        self.assertEqual(intel["selected_count"], 1)
        log = (root / ".foundry" / "session.jsonl").read_text()
        self.assertIn("finish_rejected", log)


if __name__ == "__main__":
    unittest.main()
