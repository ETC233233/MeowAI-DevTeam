"""S1-03 acceptance tests: isolated Git Worktree manager and local deterministic Verifier."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from meowteam.v1 import (
    LocalDeterministicVerifier,
    V1ControlEngine,
    WorktreeError,
    WorktreeManager,
)


def _git(repo: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() in {"path", "systemroot", "windir", "comspec", "temp", "tmp", "home", "userprofile"}
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="MeowAI Test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="MeowAI Test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    proc = subprocess.run(
        [shutil.which("git") or "git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


class WorktreeVerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        # Create a real temporary Git repository with a deterministic test script
        self.repo = self.root / "target_repo"
        self.repo.mkdir()
        _git(self.repo, "init", "--initial-branch=main")
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            "import unittest\n"
            "from calc import add\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "calc.py", "test_calc.py")
        _git(self.repo, "commit", "--no-gpg-sign", "-m", "initial commit")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD")

        # Leave an uncommitted dirty file in the user's working tree to prove isolation
        self.user_dirty_file = self.repo / "user_uncommitted.txt"
        self.user_dirty_file.write_text("do-not-touch-user-tree\n", encoding="utf-8")

        self.wm = WorktreeManager(self.root / "attempt_worktrees")
        self.verifier = LocalDeterministicVerifier(
            verifier_workspaces_root=self.root / "verifier_worktrees",
            evidence_root=self.root / "evidence",
            allowed_commands={"calc_unit": (sys.executable, "test_calc.py")},
        )
        self.engine = V1ControlEngine(self.root / "v1.sqlite3")
        self.addCleanup(self.engine.close)
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)

    def test_long_attempt_keys_keep_distinct_detached_worktrees(self):
        task = "t" * 80
        paths = set()
        for suffix in ("a", "b"):
            attempt = "x" * 79 + suffix
            prep = self.wm.prepare_attempt_worktree(repo_path=self.repo, base_sha=self.base_sha,
                                                     task_id=task, attempt_id=attempt)
            self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=prep.worktree_path)
            self.assertEqual((prep.task_id, prep.attempt_id), (task, attempt))
            self.assertTrue(prep.detached and prep.clean)
            self.assertIn(self.wm.root, prep.worktree_path.parents)
            paths.add(prep.worktree_path)
        self.assertEqual(len(paths), 2)

    def test_worktree_isolation_preserves_user_working_tree(self) -> None:
        prep = self.wm.prepare_attempt_worktree(
            repo_path=self.repo,
            base_sha=self.base_sha,
            task_id="task-iso-1",
            attempt_id="att-1",
        )
        self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=prep.worktree_path)

        self.assertTrue(prep.detached)
        self.assertTrue(prep.clean)
        self.assertEqual(prep.base_sha, self.base_sha)
        # User's uncommitted file MUST NOT leak into detached worktree
        self.assertFalse((prep.worktree_path / "user_uncommitted.txt").exists())

        # Mutate and commit inside the attempt worktree
        (prep.worktree_path / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        _git(prep.worktree_path, "add", "calc.py")
        _git(prep.worktree_path, "commit", "--no-gpg-sign", "-m", "isolated edit")
        new_sha = _git(prep.worktree_path, "rev-parse", "HEAD")
        self.assertNotEqual(new_sha, self.base_sha)

        # User's main branch, HEAD, and dirty file remain completely untouched
        self.assertEqual(_git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(self.user_dirty_file.read_text(encoding="utf-8"), "do-not-touch-user-tree\n")

        check = self.wm.inspect_candidate_commit(
            repo_path=self.repo,
            worktree_path=prep.worktree_path,
            base_sha=self.base_sha,
            candidate_sha=new_sha,
        )
        self.assertEqual(check.commit_sha, new_sha)
        self.assertTrue(check.has_commits_after_base)
        self.assertTrue(check.worktree_clean)
        self.assertEqual(check.changed_files, ("calc.py",))

    def test_rejects_wrong_sha_foreign_commit_and_unwhitelisted_command(self) -> None:
        prep = self.wm.prepare_attempt_worktree(
            repo_path=self.repo,
            base_sha=self.base_sha,
            task_id="task-sha-1",
            attempt_id="att-1",
        )
        self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=prep.worktree_path)

        # 1. Missing SHA rejected
        with self.assertRaises(WorktreeError) as ctx1:
            self.verifier.verify_commit(
                repo_path=self.repo,
                base_sha=self.base_sha,
                commit_sha="deadbeef" * 5,
                verify_cmd_id="calc_unit",
                task_id="task-sha-1",
                attempt_id="att-1",
            )
        self.assertEqual(ctx1.exception.code, "COMMIT_NOT_FOUND")

        # 2. Unwhitelisted command rejected
        with self.assertRaises(WorktreeError) as ctx2:
            self.verifier.verify_commit(
                repo_path=self.repo,
                base_sha=self.base_sha,
                commit_sha=self.base_sha,
                verify_cmd_id="rm_rf_evil",
                task_id="task-sha-1",
                attempt_id="att-1",
            )
        self.assertEqual(ctx2.exception.code, "UNSUPPORTED_VERIFY_CMD")

        # 3. Commit made in another worktree does not match att-1 HEAD -> rejected
        prep2 = self.wm.prepare_attempt_worktree(
            repo_path=self.repo,
            base_sha=self.base_sha,
            task_id="task-sha-1",
            attempt_id="att-2",
        )
        self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=prep2.worktree_path)
        (prep2.worktree_path / "note.txt").write_text("other\n", encoding="utf-8")
        _git(prep2.worktree_path, "add", "note.txt")
        _git(prep2.worktree_path, "commit", "--no-gpg-sign", "-m", "other attempt commit")
        other_sha = _git(prep2.worktree_path, "rev-parse", "HEAD")

        with self.assertRaises(WorktreeError) as ctx3:
            self.verifier.verify_commit(
                repo_path=self.repo,
                base_sha=self.base_sha,
                commit_sha=other_sha,
                verify_cmd_id="calc_unit",
                task_id="task-sha-1",
                attempt_id="att-1",
                attempt_worktree_path=prep.worktree_path,
            )
        self.assertEqual(ctx3.exception.code, "COMMIT_OWNERSHIP_MISMATCH")

        # 4. Orphan commit (not descendant of base_sha) rejected
        prep3 = self.wm.prepare_attempt_worktree(
            repo_path=self.repo,
            base_sha=self.base_sha,
            task_id="task-sha-1",
            attempt_id="att-orphan",
        )
        self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=prep3.worktree_path)
        _git(prep3.worktree_path, "checkout", "--orphan", "orphan-test")
        (prep3.worktree_path / "orphan.txt").write_text("x\n", encoding="utf-8")
        _git(prep3.worktree_path, "add", "orphan.txt")
        _git(prep3.worktree_path, "commit", "--no-gpg-sign", "-m", "orphan")
        orphan_sha = _git(prep3.worktree_path, "rev-parse", "HEAD")

        with self.assertRaises(WorktreeError) as ctx4:
            self.verifier.verify_commit(
                repo_path=self.repo,
                base_sha=self.base_sha,
                commit_sha=orphan_sha,
                verify_cmd_id="calc_unit",
                task_id="task-sha-1",
                attempt_id="att-orphan",
            )
        self.assertEqual(ctx4.exception.code, "COMMIT_NOT_DESCENDANT")

    def test_verifier_pass_and_fail_evidence_and_engine_wiring(self) -> None:
        task = self.engine.create_task(
            actor="owner",
            objective="Ensure calc handles negative numbers",
            repo_ref=str(self.repo),
            base_sha=self.base_sha,
            verify_cmd_id="calc_unit",
        )
        tid = task["task_id"]

        # --- Attempt 1: committed broken code (plus uncommitted "fix" spoof in attempt worktree) ---
        att1 = self.engine.dispatch_attempt(actor="owner", task_id=tid, dispatch_id="v-disp-1")["attempt"]
        wt1 = self.wm.prepare_attempt_worktree(
            repo_path=self.repo, base_sha=self.base_sha, task_id=tid, attempt_id=att1["attempt_id"]
        )
        self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=wt1.worktree_path)
        (wt1.worktree_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        _git(wt1.worktree_path, "add", "calc.py")
        _git(wt1.worktree_path, "commit", "--no-gpg-sign", "-m", "broken add")
        bad_sha = _git(wt1.worktree_path, "rev-parse", "HEAD")
        # Spoof attempt: write working fix WITHOUT committing -> Verifier MUST still fail on bad_sha!
        (wt1.worktree_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        self.engine.receive_client_report(
            task_id=tid,
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            report_id="rep-bad-1",
            event_type="SUBMITTED",
            commit_sha=bad_sha,
        )
        res_fail = self.verifier.verify_and_record(
            engine=self.engine, repo_path=self.repo, task_id=tid, attempt_id=att1["attempt_id"]
        )
        self.assertNotEqual(res_fail["verification"].exit_code, 0)
        self.assertEqual(res_fail["attempt"]["status"], "FAILED")
        self.assertEqual(res_fail["task"]["status"], "OPEN")
        self.assertTrue(Path(res_fail["verification"].log_path).is_file())
        ev_fail = json.loads(Path(res_fail["verification"].evidence_ref).read_text(encoding="utf-8"))
        self.assertEqual(ev_fail["commit_sha"], bad_sha)
        self.assertNotEqual(ev_fail["exit_code"], 0)
        # Slot was released after verification failure
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 0)

        # --- Attempt 2: committed valid regression test ---
        att2 = self.engine.dispatch_attempt(actor="owner", task_id=tid, dispatch_id="v-disp-2")["attempt"]
        wt2 = self.wm.prepare_attempt_worktree(
            repo_path=self.repo, base_sha=self.base_sha, task_id=tid, attempt_id=att2["attempt_id"]
        )
        self.addCleanup(self.wm.cleanup_worktree, repo_path=self.repo, worktree_path=wt2.worktree_path)
        (wt2.worktree_path / "test_calc.py").write_text(
            "import unittest\n"
            "from calc import add\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "    def test_add_negative(self):\n"
            "        self.assertEqual(add(-2, 5), 3)\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        _git(wt2.worktree_path, "add", "test_calc.py")
        _git(wt2.worktree_path, "commit", "--no-gpg-sign", "-m", "add negative test")
        good_sha = _git(wt2.worktree_path, "rev-parse", "HEAD")

        self.engine.receive_client_report(
            task_id=tid,
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            report_id="rep-good-1",
            event_type="SUBMITTED",
            commit_sha=good_sha,
        )
        res_pass = self.verifier.verify_and_record(
            engine=self.engine, repo_path=self.repo, task_id=tid, attempt_id=att2["attempt_id"]
        )
        self.assertEqual(res_pass["verification"].exit_code, 0)
        self.assertEqual(res_pass["attempt"]["status"], "VERIFIED")
        self.assertEqual(res_pass["task"]["status"], "VERIFIED")
        self.assertEqual(res_pass["task"]["verified_commit_sha"], good_sha)
        ev_pass = json.loads(Path(res_pass["verification"].evidence_ref).read_text(encoding="utf-8"))
        self.assertEqual(ev_pass["exit_code"], 0)
        self.assertEqual(ev_pass["commit_sha"], good_sha)


if __name__ == "__main__":
    unittest.main()
