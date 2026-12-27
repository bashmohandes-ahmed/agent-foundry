# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Day 2: patch engine v2 — atomic multi-file patches, fuzzy anchor
recovery, byte-exact undo/redo. Roadmap done-when: a failed patch
leaves the workspace untouched; undo restores byte-exact."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_foundry import patches as patch_mod
from agent_foundry.agent import Agent
from agent_foundry.cli import main as cli_main
from agent_foundry.policy import Decision, Policy
from agent_foundry.providers import MockProvider
from agent_foundry.workspace import Workspace, WorkspaceError


def tmp_ws(files: dict) -> Path:
    root = Path(tempfile.mkdtemp())
    for name, content in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)
    return root


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file() and ".foundry" not in p.parts}


class TestAtomicity(unittest.TestCase):
    def test_multi_file_patch_lands_together(self):
        root = tmp_ws({"a.py": "x = 1\n", "pkg/b.py": "y = 2\n"})
        ws = Workspace(root)
        out = ws.apply_patch([
            {"path": "a.py", "old": "x = 1", "new": "x = 10"},
            {"path": "pkg/b.py", "old": "y = 2", "new": "y = 20"},
            {"path": "pkg/c.py", "action": "create", "new": "z = 3\n"},
        ], label="bump")
        self.assertEqual(sorted(out["files_changed"]),
                         ["a.py", "pkg/b.py", "pkg/c.py"])
        self.assertEqual((root / "a.py").read_text(), "x = 10\n")
        self.assertEqual((root / "pkg/c.py").read_text(), "z = 3\n")

    def test_failed_patch_leaves_workspace_untouched(self):
        root = tmp_ws({"a.py": "x = 1\n", "b.py": "y = 2\n"})
        before = snapshot(root)
        ws = Workspace(root)
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([
                {"path": "a.py", "old": "x = 1", "new": "x = 99"},
                {"path": "b.py", "old": "no such anchor anywhere", "new": "y = 99"},
                {"path": "new.py", "action": "create", "new": "nope\n"},
            ])
        self.assertEqual(snapshot(root), before)      # byte-for-byte
        self.assertEqual(ws.patch_history()["undo"], [])  # nothing journalled

    def test_sequential_ops_on_same_file(self):
        root = tmp_ws({"a.py": "x = 1\ny = 2\n"})
        Workspace(root).apply_patch([
            {"path": "a.py", "old": "x = 1", "new": "x = 10"},
            {"path": "a.py", "old": "y = 2", "new": "y = 20"},
        ])
        self.assertEqual((root / "a.py").read_text(), "x = 10\ny = 20\n")

    def test_create_existing_and_delete_missing_fail_atomically(self):
        root = tmp_ws({"a.py": "x = 1\n"})
        ws = Workspace(root)
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([{"path": "a.py", "action": "create", "new": "z\n"}])
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([{"path": "ghost.py", "action": "delete"}])
        self.assertEqual((root / "a.py").read_text(), "x = 1\n")

    def test_noop_and_empty_transactions_refused(self):
        root = tmp_ws({"a.py": "x = 1\n"})
        ws = Workspace(root)
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([])
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([{"path": "a.py", "old": "x = 1", "new": "x = 1"}])
        with self.assertRaises(WorkspaceError):
            ws.write_file("a.py", "x = 1\n")

    def test_path_escape_and_symlink_refused(self):
        root = tmp_ws({"a.py": "x = 1\n", "real.py": "y = 2\n"})
        (root / "link.py").symlink_to(root / "real.py")
        ws = Workspace(root)
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([{"path": "../outside.py", "action": "create",
                             "new": "z\n"}])
        with self.assertRaises(WorkspaceError):
            ws.apply_patch([{"path": "link.py", "old": "y = 2", "new": "y = 3"}])
        self.assertEqual((root / "real.py").read_text(), "y = 2\n")

    def test_mid_commit_failure_rolls_back(self):
        root = tmp_ws({"a.py": "x = 1\n", "b.py": "y = 2\n"})
        before = snapshot(root)
        ws = Workspace(root)
        real_write = patch_mod._atomic_write
        calls = {"n": 0}

        def flaky(target, data):
            calls["n"] += 1
            if calls["n"] == 2:      # second file blows up mid-commit
                raise OSError("simulated disk failure")
            return real_write(target, data)

        with mock.patch.object(patch_mod, "_atomic_write", flaky):
            with self.assertRaises(WorkspaceError) as ctx:
                ws.apply_patch([
                    {"path": "a.py", "old": "x = 1", "new": "x = 99"},
                    {"path": "b.py", "old": "y = 2", "new": "y = 99"},
                ])
        self.assertIn("rolled back", str(ctx.exception))
        self.assertEqual(snapshot(root), before)
        self.assertEqual(ws.patch_history()["undo"], [])


class TestFuzzyAnchors(unittest.TestCase):
    def test_whitespace_recovery_reindents(self):
        root = tmp_ws({"a.py": "def f():\n        return 1\n"})
        ws = Workspace(root)
        out = ws.patch_file("a.py", "    return  1", "    return  2")
        self.assertEqual(out["anchor"]["method"], "whitespace")
        self.assertEqual((root / "a.py").read_text(),
                         "def f():\n        return  2\n")

    def test_similarity_recovery_unique_winner(self):
        root = tmp_ws({"a.py": "total = price * quantity\n"
                                "name = user.display_name\n"})
        ws = Workspace(root)
        out = ws.patch_file("a.py", "total = price * quantty",
                            "total = price * quantity * tax")
        self.assertEqual(out["anchor"]["method"], "similarity")
        self.assertGreaterEqual(out["anchor"]["score"], 0.92)
        self.assertIn("quantity * tax", (root / "a.py").read_text())

    def test_ambiguous_fuzzy_fails_and_changes_nothing(self):
        root = tmp_ws({"a.py": "    return 1\n        return 1\n"})
        before = snapshot(root)
        ws = Workspace(root)
        with self.assertRaises(WorkspaceError):
            ws.patch_file("a.py", "\treturn 1", "\treturn 2")
        self.assertEqual(snapshot(root), before)

    def test_exact_ambiguous_anchor_never_guesses(self):
        root = tmp_ws({"a.py": "x = 1\nx = 1\n"})
        with self.assertRaises(WorkspaceError):
            Workspace(root).patch_file("a.py", "x = 1", "x = 2")
        self.assertEqual((root / "a.py").read_text(), "x = 1\nx = 1\n")

    def test_fuzzy_can_be_disabled(self):
        root = tmp_ws({"a.py": "        return 1\n"})
        with self.assertRaises(WorkspaceError):
            Workspace(root).patch_file("a.py", "    return  1", "    return  2",
                                       allow_fuzzy=False)


class TestUndoRedo(unittest.TestCase):
    def test_undo_restores_byte_exact_crlf_and_no_trailing_newline(self):
        original = b"line one\r\nline two"          # CRLF, no final newline
        root = tmp_ws({"a.txt": original})
        ws = Workspace(root)
        ws.patch_file("a.txt", "line two", "line 2")
        self.assertNotEqual((root / "a.txt").read_bytes(), original)
        ws.undo_patch()
        self.assertEqual((root / "a.txt").read_bytes(), original)

    def test_undo_create_deletes_and_undo_delete_recreates(self):
        root = tmp_ws({"keep.py": "k = 1\n", "gone.py": "g = 1\n"})
        ws = Workspace(root)
        ws.apply_patch([
            {"path": "sub/new.py", "action": "create", "new": "n = 1\n"},
            {"path": "gone.py", "action": "delete"},
        ], label="swap")
        self.assertTrue((root / "sub/new.py").exists())
        self.assertFalse((root / "gone.py").exists())
        ws.undo_patch()
        self.assertFalse((root / "sub/new.py").exists())
        self.assertFalse((root / "sub").exists())   # created dir pruned
        self.assertEqual((root / "gone.py").read_text(), "g = 1\n")
        ws.redo_patch()
        self.assertTrue((root / "sub/new.py").exists())
        self.assertFalse((root / "gone.py").exists())

    def test_undo_stack_order_and_persistence(self):
        root = tmp_ws({"a.py": "x = 0\n"})
        ws = Workspace(root)
        ws.patch_file("a.py", "x = 0", "x = 1")
        ws.patch_file("a.py", "x = 1", "x = 2")
        # A fresh Workspace (new process equivalent) sees the same stack.
        ws2 = Workspace(root)
        self.assertEqual(len(ws2.patch_history()["undo"]), 2)
        ws2.undo_patch()
        self.assertEqual((root / "a.py").read_text(), "x = 1\n")
        ws2.undo_patch()
        self.assertEqual((root / "a.py").read_text(), "x = 0\n")
        with self.assertRaises(WorkspaceError):
            ws2.undo_patch()

    def test_undo_refuses_to_clobber_later_edits_unless_forced(self):
        root = tmp_ws({"a.py": "x = 0\n"})
        ws = Workspace(root)
        ws.patch_file("a.py", "x = 0", "x = 1")
        (root / "a.py").write_text("x = 999  # human edit\n")
        with self.assertRaises(WorkspaceError):
            ws.undo_patch()
        self.assertEqual((root / "a.py").read_text(), "x = 999  # human edit\n")
        self.assertEqual(len(ws.patch_history()["undo"]), 1)  # stack intact
        ws.undo_patch(force=True)
        self.assertEqual((root / "a.py").read_text(), "x = 0\n")

    def test_new_patch_clears_redo(self):
        root = tmp_ws({"a.py": "x = 0\n"})
        ws = Workspace(root)
        ws.patch_file("a.py", "x = 0", "x = 1")
        ws.undo_patch()
        ws.patch_file("a.py", "x = 0", "x = 5")
        with self.assertRaises(WorkspaceError):
            ws.redo_patch()

    def test_write_file_is_undoable(self):
        root = tmp_ws({"a.py": "old\n"})
        ws = Workspace(root)
        ws.write_file("a.py", "new\n")
        ws.undo_patch()
        self.assertEqual((root / "a.py").read_text(), "old\n")


class TestPolicyAndAgent(unittest.TestCase):
    def test_policy_checks_every_op_path(self):
        p = Policy(mode="auto")
        v = p.classify("apply_patch", {"ops": [
            {"path": "a.py", "old": "x", "new": "y"},
            {"path": ".env", "old": "x", "new": "y"}]})
        self.assertIs(v.decision, Decision.DENY)
        v = p.classify("apply_patch", {"ops": [{"path": "../x.py"}]})
        self.assertIs(v.decision, Decision.DENY)
        v = p.classify("apply_patch", {"ops": []})
        self.assertIs(v.decision, Decision.DENY)

    def test_observe_denies_patch_and_undo_history_is_read(self):
        p = Policy(mode="observe")
        self.assertIs(p.classify("apply_patch",
                                 {"ops": [{"path": "a.py"}]}).decision,
                      Decision.DENY)
        self.assertIs(p.classify("undo_patch", {}).decision, Decision.DENY)
        self.assertIs(p.classify("patch_history", {}).decision, Decision.ALLOW)

    def test_agent_apply_patch_then_undo_end_to_end(self):
        root = tmp_ws({
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "import unittest\nfrom calc import add\n\n\n"
                            "class T(unittest.TestCase):\n"
                            "    def test_add(self):\n"
                            "        self.assertEqual(add(2, 3), 5)\n"})
        script = [
            {"tool": "apply_patch", "args": {"label": "fix add", "ops": [
                {"path": "calc.py", "old": "return a - b",
                 "new": "return a + b"}]}},
            {"tool": "run_command",
             "args": {"command": "python3 -m unittest -q"}},
            {"tool": "finish", "args": {"summary": "fixed"}},
        ]
        agent = Agent(root, MockProvider(script), policy=Policy(mode="auto"),
                      verify_command="python3 -m unittest -q")
        result = agent.run("fix add")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.evidence["verified"])
        Workspace(root).undo_patch()
        self.assertIn("return a - b", (root / "calc.py").read_text())

    def test_cli_undo_and_history(self):
        root = tmp_ws({"a.py": "x = 0\n"})
        Workspace(root).patch_file("a.py", "x = 0", "x = 1")
        self.assertEqual(cli_main(["patch-history", str(root)]), 0)
        self.assertEqual(cli_main(["undo", str(root)]), 0)
        self.assertEqual((root / "a.py").read_text(), "x = 0\n")
        self.assertEqual(cli_main(["redo", str(root)]), 0)
        self.assertEqual((root / "a.py").read_text(), "x = 1\n")
        self.assertEqual(cli_main(["undo", str(root)]), 0)
        self.assertEqual(cli_main(["undo", str(root)]), 1)  # nothing left


if __name__ == "__main__":
    unittest.main()
