# Copyright (c) 2026 Ahmed Farag. All Rights Reserved.
# Proprietary software - see LICENSE. No use, copying, modification,
# or distribution without prior written permission.

"""Day 4: git worktree isolation — parallel tasks, diff review,
PR-ready summary, safe commit/remove."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from agent_foundry.agent import Agent
from agent_foundry.policy import Decision, Policy
from agent_foundry.providers import MockProvider
from agent_foundry.worktrees import (WorktreeError, WorktreeManager,
                                     slugify)


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=60)
    if proc.returncode != 0:
        raise AssertionError(f"git {args}: {proc.stderr}")
    return proc.stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git required")
class WorktreeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foundry-wt-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "Tester")
        (self.repo / "app.py").write_text("VALUE = 1\n")
        (self.repo / "README.md").write_text("# fixture\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "initial")
        self.mgr = WorktreeManager(self.repo,
                                   worktrees_root=self.tmp / "wts")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestSlug(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(slugify("Fix Auth Bug!"), "fix-auth-bug")
        self.assertEqual(slugify("  --weird__name-- "), "weird-name")
        self.assertEqual(slugify(""), "")
        self.assertTrue(slugify("إصلاح خطأ").startswith("task-"))
        self.assertEqual(slugify("إصلاح خطأ"), slugify("إصلاح خطأ"))
        self.assertLessEqual(len(slugify("x " * 100)), 48)


class TestCreate(WorktreeFixture):
    def test_create_branch_path_and_metadata(self):
        wt = self.mgr.create("Fix auth bug")
        self.assertEqual(wt.branch, "foundry/fix-auth-bug")
        self.assertTrue(Path(wt.path).is_dir())
        self.assertEqual((Path(wt.path) / "app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(git(Path(wt.path), "branch", "--show-current"),
                         "foundry/fix-auth-bug")
        meta = json.loads((Path(wt.path) / ".foundry" / "task.json").read_text())
        self.assertEqual(meta["base_commit"], wt.base_commit)
        self.assertEqual(wt.base_dirty, [])

    def test_same_task_twice_gets_distinct_isolation(self):
        a = self.mgr.create("Same task")
        b = self.mgr.create("Same task")
        self.assertNotEqual(a.id, b.id)
        self.assertNotEqual(a.branch, b.branch)
        self.assertNotEqual(a.path, b.path)

    def test_parallel_tasks_edit_same_file_without_colliding(self):
        a = self.mgr.create("Task A")
        b = self.mgr.create("Task B")
        (Path(a.path) / "app.py").write_text("VALUE = 100  # A\n")
        (Path(b.path) / "app.py").write_text("VALUE = 200  # B\n")
        self.assertIn("100", (Path(a.path) / "app.py").read_text())
        self.assertIn("200", (Path(b.path) / "app.py").read_text())
        # Main checkout untouched by either task.
        self.assertEqual((self.repo / "app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        da, db = self.mgr.diff(a.id), self.mgr.diff(b.id)
        self.assertIn("100", da["diff"])
        self.assertNotIn("200", da["diff"])
        self.assertIn("200", db["diff"])

    def test_concurrent_creators_never_claim_same_id(self):
        results, errors = [], []

        def make():
            try:
                results.append(WorktreeManager(
                    self.repo, worktrees_root=self.tmp / "wts"
                ).create("Race task").id)
            except Exception as exc:  # noqa: BLE001 - collected for assert
                errors.append(str(exc))

        threads = [threading.Thread(target=make) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 6)

    def test_dirty_main_checkout_is_reported_not_carried_over(self):
        (self.repo / "app.py").write_text("VALUE = 999  # uncommitted\n")
        wt = self.mgr.create("Isolated task")
        self.assertEqual(wt.base_dirty, ["app.py"])
        self.assertEqual((Path(wt.path) / "app.py").read_text(), "VALUE = 1\n")

    def test_bad_base_ref_and_option_injection_rejected(self):
        for ref in ("no-such-ref", "--upload-pack=touch", "-b", ""):
            with self.assertRaises(WorktreeError):
                self.mgr.create("Task", base_ref=ref)

    def test_empty_repository_has_no_head_to_branch_from(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        git(empty, "init", "-q", "-b", "main")
        with self.assertRaises(WorktreeError):
            WorktreeManager(empty, worktrees_root=self.tmp / "w2").create("Task")

    def test_not_a_git_repository(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(WorktreeError):
            WorktreeManager(plain)

    def test_base_ref_branch_is_pinned(self):
        git(self.repo, "checkout", "-qb", "feature")
        (self.repo / "app.py").write_text("VALUE = 2\n")
        git(self.repo, "commit", "-aqm", "feature change")
        git(self.repo, "checkout", "-q", "main")
        wt = self.mgr.create("From feature", base_ref="feature")
        self.assertEqual((Path(wt.path) / "app.py").read_text(), "VALUE = 2\n")
        self.assertEqual(wt.base_ref, "feature")


class TestDiffAndSummary(WorktreeFixture):
    def test_diff_covers_committed_uncommitted_and_untracked(self):
        wt = self.mgr.create("Change things")
        p = Path(wt.path)
        (p / "app.py").write_text("VALUE = 2\n")
        self.mgr.commit(wt.id, "bump value")
        (p / "README.md").write_text("# fixture\nmore\n")
        (p / "new.py").write_text("X = 1\nY = 2\n")
        review = self.mgr.diff(wt.id)
        paths = {f["path"]: f for f in review["files"]}
        self.assertEqual(set(paths), {"app.py", "README.md", "new.py"})
        self.assertTrue(paths["new.py"]["untracked"])
        self.assertEqual(paths["new.py"]["insertions"], 2)
        self.assertIn("new.py", review["diff"])
        self.assertEqual(len(review["commits_ahead"]), 1)
        self.assertIn("README.md", review["dirty_files"])
        self.assertNotIn(".foundry/task.json",
                         [f["path"] for f in review["files"]])

    def test_clean_worktree_diff_is_empty(self):
        wt = self.mgr.create("Nothing yet")
        review = self.mgr.diff(wt.id)
        self.assertEqual(review["files"], [])
        self.assertEqual(review["insertions"], 0)

    def test_summary_is_pr_ready_and_honest_about_verification(self):
        wt = self.mgr.create("Bump the value")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        summary = self.mgr.summary(wt.id)
        self.assertEqual(summary["title"], "Bump the value")
        self.assertIn("app.py", summary["body_markdown"])
        self.assertIn("Not recorded", summary["body_markdown"])
        self.assertTrue(summary["merge_check"]["clean"])
        verified = self.mgr.summary(
            wt.id, verification="`python3 -m unittest` — 81 tests, OK")
        self.assertIn("81 tests, OK", verified["body_markdown"])
        self.assertNotIn("Not recorded", verified["body_markdown"])

    def test_merge_conflict_is_detected(self):
        wt = self.mgr.create("Conflicting change")
        (Path(wt.path) / "app.py").write_text("VALUE = 100\n")
        self.mgr.commit(wt.id, "task value")
        (self.repo / "app.py").write_text("VALUE = 200\n")
        git(self.repo, "commit", "-aqm", "main value")
        # Summary checks against the base branch's current state when
        # the task was created from a named branch.
        wt2 = self.mgr.create("Second", base_ref="main")
        (Path(wt2.path) / "app.py").write_text("VALUE = 300\n")
        self.mgr.commit(wt2.id, "second value")
        (self.repo / "app.py").write_text("VALUE = 400\n")
        git(self.repo, "commit", "-aqm", "main moves again")
        summary = self.mgr.summary(wt2.id)
        self.assertFalse(summary["merge_check"]["clean"])
        self.assertIn("app.py", summary["merge_check"]["conflicted_files"])
        self.assertIn("Conflicts", summary["body_markdown"])


class TestCommitRemove(WorktreeFixture):
    def test_commit_excludes_foundry_metadata(self):
        wt = self.mgr.create("Commit me")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        result = self.mgr.commit(wt.id, "bump")
        self.assertEqual(result["files"], ["app.py"])
        tracked = git(Path(wt.path), "ls-files")
        self.assertNotIn(".foundry", tracked)

    def test_commit_refuses_secret_like_paths(self):
        wt = self.mgr.create("Leak attempt")
        (Path(wt.path) / ".env").write_text("KEY=abc\n")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        with self.assertRaises(WorktreeError):
            self.mgr.commit(wt.id, "oops")
        # Nothing committed, nothing left staged.
        self.assertEqual(git(Path(wt.path), "diff", "--cached", "--name-only"), "")
        self.assertEqual(self.mgr.diff(wt.id)["commits_ahead"], [])

    def test_commit_nothing_and_empty_message(self):
        wt = self.mgr.create("No changes")
        with self.assertRaises(WorktreeError):
            self.mgr.commit(wt.id, "empty")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        with self.assertRaises(WorktreeError):
            self.mgr.commit(wt.id, "  ")

    def test_remove_refuses_dirty_then_force_works(self):
        wt = self.mgr.create("Dirty task")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        with self.assertRaises(WorktreeError):
            self.mgr.remove(wt.id)
        result = self.mgr.remove(wt.id, force=True, delete_branch=True)
        self.assertTrue(result["branch_deleted"])
        self.assertFalse(Path(wt.path).exists())
        with self.assertRaises(WorktreeError):
            self.mgr.get(wt.id)

    def test_remove_clean_keeps_branch_by_default(self):
        wt = self.mgr.create("Clean task")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        self.mgr.commit(wt.id, "work")
        result = self.mgr.remove(wt.id)
        self.assertFalse(result["branch_deleted"])
        self.assertEqual(git(self.repo, "rev-parse", "--verify",
                             f"refs/heads/{wt.branch}").__len__(), 40)

    def test_delete_unmerged_branch_needs_force(self):
        wt = self.mgr.create("Unmerged task")
        (Path(wt.path) / "app.py").write_text("VALUE = 2\n")
        self.mgr.commit(wt.id, "work")
        with self.assertRaises(WorktreeError):
            self.mgr.remove(wt.id, delete_branch=True)

    def test_missing_directory_reports_missing_not_healthy(self):
        wt = self.mgr.create("Vanishing task")
        shutil.rmtree(wt.path)
        listed = {e["id"]: e for e in self.mgr.list()}
        self.assertEqual(listed[wt.id]["status"], "missing")
        pruned = self.mgr.prune()
        self.assertIn(wt.id, pruned["missing"])
        with self.assertRaises(WorktreeError):
            self.mgr.diff(wt.id)

    def test_unknown_id(self):
        with self.assertRaises(WorktreeError):
            self.mgr.get("nope")
        with self.assertRaises(WorktreeError):
            self.mgr.get("../../etc")


class TestAgentIntegration(WorktreeFixture):
    def test_agent_runs_inside_worktree_and_evidence_carries_it(self):
        wt = self.mgr.create("Fix the value")
        script = [
            {"thought": "patch", "tool": "patch_file",
             "args": {"path": "app.py", "old": "VALUE = 1",
                      "new": "VALUE = 2"}},
            {"thought": "review own diff", "tool": "worktree_status",
             "args": {}},
            {"thought": "verify", "tool": "run_command",
             "args": {"command": "python3 -c \"import app; assert app.VALUE == 2\""}},
            {"thought": "done", "tool": "finish",
             "args": {"summary": "value bumped in isolation"}},
        ]
        agent = Agent(Path(wt.path), MockProvider(script),
                      policy=Policy(mode="auto"),
                      verify_command="python3 -c \"import app; assert app.VALUE == 2\"",
                      task_worktree=wt.to_dict())
        result = agent.run("Fix the value")
        self.assertEqual(result.status, "done")
        self.assertTrue(result.evidence["verified"])
        self.assertEqual(result.evidence["worktree"]["branch"], wt.branch)
        self.assertEqual(result.evidence["worktree"]["id"], wt.id)
        # Main checkout still has the old value.
        self.assertEqual((self.repo / "app.py").read_text(), "VALUE = 1\n")

    def test_worktree_status_is_read_only_in_policy(self):
        verdict = Policy(mode="observe").classify("worktree_status", {})
        self.assertEqual(verdict.decision, Decision.ALLOW)


if __name__ == "__main__":
    unittest.main()
