"""P0-1 tests: AC-01 Codex worktree auto-commit/SUBMITTED + AC-02 structured QA verdict."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.hub_routes import parse_codex_qa_verdict
from meowteam.v1.profiles import default_model_profiles
from meowteam.v1.verifier import LocalDeterministicVerifier
from meowteam.v1.worktree import WorktreeError, WorktreeManager


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


class P0CodexCallbacksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "demo-repo"
        self.wt_root = self.root / "worktrees"
        self.ver_root = self.root / "verifier-worktrees"
        self.ev_root = self.root / "evidence"
        for d in (self.repo, self.wt_root, self.ver_root, self.ev_root):
            d.mkdir(parents=True, exist_ok=True)

        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "MeowAI Test")
        _git(self.repo, "config", "user.email", "test@meowai.local")
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init baseline")
        self.base_sha = _git(self.repo, "rev-parse", "HEAD")

        profiles = default_model_profiles(enable_codex_dispatch=True, enable_flagship_models=True)
        self.engine = V1ControlEngine(self.root / "v1.sqlite3", profiles=profiles)
        self.addCleanup(self.engine.close)
        self.engine.set_pool_state(
            pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=600.0, source="test"
        )
        self.wt_mgr = WorktreeManager(self.wt_root)
        self.verifier = LocalDeterministicVerifier(
            verifier_workspaces_root=self.ver_root,
            evidence_root=self.ev_root,
            allowed_commands={"test_calc": (sys.executable, "-m", "unittest", "test_calc.py")},
            timeout_seconds=30.0,
        )

    def _produce_verified_candidate(self) -> tuple[str, str, str]:
        task = self.engine.create_task(
            actor="leader",
            objective="Add multiply to calc.py",
            repo_ref="demo-repo",
            base_sha=self.base_sha,
            verify_cmd_id="test_calc",
        )
        tid = task["task_id"]
        disp = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id="p01-impl-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        aid = disp["attempt"]["attempt_id"]
        wt = self.wt_mgr.prepare_attempt_worktree(
            repo_path=self.repo, task_id=tid, attempt_id=aid, base_sha=self.base_sha
        )
        # Simulate Codex writing files in worktree without committing (Windows sandbox behavior)
        (wt.worktree_path / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef multiply(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        (wt.worktree_path / "test_calc.py").write_text(
            "import unittest\nfrom calc import add, multiply\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(1, 2), 3)\n"
            "    def test_mul(self): self.assertEqual(multiply(3, 4), 12)\n",
            encoding="utf-8",
        )
        sha = self.wt_mgr.submit_attempt_worktree(
            repo_path=self.repo, worktree_path=wt.worktree_path, base_sha=self.base_sha
        )
        self.engine.receive_client_report(
            task_id=tid,
            attempt_id=aid,
            dispatch_id="p01-impl-01",
            report_id="rep-sub-01",
            event_type="SUBMITTED",
            commit_sha=sha,
            payload={"execution_status": "submitted"},
            source="codex_cli_adapter",
        )
        ver = self.verifier.verify_and_record(
            engine=self.engine, repo_path=self.repo, task_id=tid, attempt_id=aid
        )
        self.assertEqual(ver["verification"].exit_code, 0)
        return tid, aid, sha

    def _record_codex_qa_evidence(self, tid: str, qa_aid: str, dispatch_id: str, model: str, effort: str) -> None:
        self.engine.record_attempt_param_evidence(
            task_id=tid,
            attempt_id=qa_aid,
            dispatch_id=dispatch_id,
            observed_model=model,
            observed_effort=effort,
            evidence_ref="codex-thread://qa-01",
            source="codex_cli_adapter",
        )
        cred = self.engine.issue_runner_stop_credential(
            adapter_id="codex_cli_adapter",
            task_id=tid,
            attempt_id=qa_aid,
            dispatch_id=dispatch_id,
        )
        self.engine.record_attempt_stop_confirmation(
            attempt_id=qa_aid,
            dispatch_id=dispatch_id,
            client_state="STOPPED",
            evidence_ref="codex-exit://qa-01",
            adapter_token=cred["adapter_token"],
        )

    def test_parse_codex_qa_verdict_strict_pass_fail_and_rejects_malformed(self) -> None:
        sha = "a" * 40
        ok_msg = f"Reviewed diff.\n```json\n{{\"verdict\":\"PASS\",\"checked_sha\":\"{sha}\",\"findings\":[]}}\n```"
        parsed = parse_codex_qa_verdict(ok_msg, sha)
        self.assertEqual(parsed["verdict"], "PASS")
        self.assertEqual(parsed["checked_sha"], sha)

        fail_msg = f"Found issue.\n```json\n{{\"verdict\":\"FAIL\",\"checked_sha\":\"{sha}\",\"findings\":[\"missing zero test\"]}}\n```"
        parsed_fail = parse_codex_qa_verdict(fail_msg, sha)
        self.assertEqual(parsed_fail["verdict"], "FAIL")
        self.assertEqual(parsed_fail["findings"], ["missing zero test"])

        for bad in (
            "PASS without json block",
            f"```json\n{{\"verdict\":\"PASS\",\"checked_sha\":\"{'b'*40}\",\"findings\":[]}}\n```",
            f"```json\n{{\"verdict\":\"FAIL\",\"checked_sha\":\"{sha}\",\"findings\":[]}}\n```",
            f"```json\n{{\"verdict\":\"PASS\",\"verdict\":\"FAIL\",\"checked_sha\":\"{sha}\",\"findings\":[\"x\"]}}\n```",
            f"```json\n{{\"verdict\":\"PASS\",\"checked_sha\":\"{sha}\",\"findings\":[],\"extra\":1}}\n```",
            f"```json\n{{\"verdict\":\"PASS\",\"checked_sha\":\"{sha}\",\"findings\":[]}}\n```\nextra trailing text",
        ):
            with self.assertRaises(ValueError):
                parse_codex_qa_verdict(bad, sha)

    def test_ac01_worktree_submit_auto_commits_and_rejects_empty_diff(self) -> None:
        tid, aid, sha = self._produce_verified_candidate()
        task = self.engine.get_task(tid)
        self.assertEqual(task["status"], "VERIFIED")
        self.assertEqual(task["verified_commit_sha"], sha)
        self.assertNotEqual(sha, self.base_sha)

        # No-op worktree must fail closed with NO_CANDIDATE_CHANGES
        wt_empty = self.wt_mgr.prepare_attempt_worktree(
            repo_path=self.repo, task_id="empty-t", attempt_id="empty-a", base_sha=self.base_sha
        )
        with self.assertRaises(WorktreeError) as ctx:
            self.wt_mgr.submit_attempt_worktree(
                repo_path=self.repo, worktree_path=wt_empty.worktree_path, base_sha=self.base_sha
            )
        self.assertEqual(ctx.exception.code, "NO_CANDIDATE_CHANGES")

    def test_ac02_managed_codex_qa_passed_updates_review_constraints(self) -> None:
        tid, _aid, sha = self._produce_verified_candidate()
        qa = self.engine.dispatch_qa_review(
            actor="leader",
            task_id=tid,
            dispatch_id="p01-qa-pass-01",
            target_commit_sha=sha,
            model="gpt-6.3-astra",
            effort="high",
        )
        qa_aid = qa["attempt"]["attempt_id"]
        wt_qa = self.wt_mgr.prepare_attempt_worktree(
            repo_path=self.repo, task_id=tid, attempt_id=qa_aid, base_sha=sha
        )
        self.engine.set_attempt_workspace(
            attempt_id=qa_aid, dispatch_id="p01-qa-pass-01", workspace_path=str(wt_qa.worktree_path)
        )
        self._record_codex_qa_evidence(tid, qa_aid, "p01-qa-pass-01", "gpt-6.3-astra", "high")

        res = self.engine.receive_client_report(
            task_id=tid,
            attempt_id=qa_aid,
            dispatch_id="p01-qa-pass-01",
            report_id="rep-qa-pass-01",
            event_type="QA_PASSED",
            commit_sha=sha,
            payload={"verdict": "PASSED", "checked_sha": sha, "findings": []},
            evidence_ref="codex-exit://qa-01",
            source="codex_cli_adapter",
            worktree_manager=self.wt_mgr,
        )
        self.assertEqual(res["outcome"], "RECORDED")
        constraints = self.engine.review_constraints(self.engine.get_task(tid))
        self.assertTrue(constraints["passed"])
        self.assertFalse(constraints["rejected"])

    def test_ac02_managed_codex_qa_failed_returns_candidate_to_original_executor(self) -> None:
        tid, _aid, sha = self._produce_verified_candidate()
        qa = self.engine.dispatch_qa_review(
            actor="leader",
            task_id=tid,
            dispatch_id="p01-qa-fail-01",
            target_commit_sha=sha,
            model="gpt-6.3-astra",
            effort="high",
        )
        qa_aid = qa["attempt"]["attempt_id"]
        wt_qa = self.wt_mgr.prepare_attempt_worktree(
            repo_path=self.repo, task_id=tid, attempt_id=qa_aid, base_sha=sha
        )
        self.engine.set_attempt_workspace(
            attempt_id=qa_aid, dispatch_id="p01-qa-fail-01", workspace_path=str(wt_qa.worktree_path)
        )
        self._record_codex_qa_evidence(tid, qa_aid, "p01-qa-fail-01", "gpt-6.3-astra", "high")

        res = self.engine.receive_client_report(
            task_id=tid,
            attempt_id=qa_aid,
            dispatch_id="p01-qa-fail-01",
            report_id="rep-qa-fail-01",
            event_type="QA_FAILED",
            commit_sha=sha,
            payload={
                "verdict": "FAILED",
                "checked_sha": sha,
                "failure_kind": "candidate",
                "findings": ["missing negative input test"],
            },
            evidence_ref="codex-exit://qa-01",
            source="codex_cli_adapter",
            worktree_manager=self.wt_mgr,
        )
        self.assertEqual(res["outcome"], "RECORDED")
        self.assertIn("returned", res)
        updated_task = self.engine.get_task(tid)
        self.assertEqual(updated_task["status"], "OPEN")
        self.assertIsNone(updated_task["verified_attempt_id"])
        constraints = self.engine.review_constraints(updated_task)
        self.assertEqual(constraints["executor"], "gpt-6.2-sol")

    def test_ac02_managed_codex_qa_rejects_unverified_params_and_dirty_checkout(self) -> None:
        tid, _aid, sha = self._produce_verified_candidate()
        # Self-review must be rejected at dispatch
        with self.assertRaises(EngineError) as self_ctx:
            self.engine.dispatch_qa_review(
                actor="leader",
                task_id=tid,
                dispatch_id="p01-qa-self",
                target_commit_sha=sha,
                model="gpt-6.2-sol",
                effort="medium",
            )
        self.assertEqual(self_ctx.exception.code, "SELF_REVIEW_FORBIDDEN")

        qa = self.engine.dispatch_qa_review(
            actor="leader",
            task_id=tid,
            dispatch_id="p01-qa-guard-01",
            target_commit_sha=sha,
            model="gpt-6.3-astra",
            effort="high",
        )
        qa_aid = qa["attempt"]["attempt_id"]
        wt_qa = self.wt_mgr.prepare_attempt_worktree(
            repo_path=self.repo, task_id=tid, attempt_id=qa_aid, base_sha=sha
        )
        self.engine.set_attempt_workspace(
            attempt_id=qa_aid, dispatch_id="p01-qa-guard-01", workspace_path=str(wt_qa.worktree_path)
        )

        # Missing param evidence -> QA_EVIDENCE_PENDING
        with self.assertRaises(EngineError) as ev_ctx:
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=qa_aid,
                dispatch_id="p01-qa-guard-01",
                report_id="rep-no-ev",
                event_type="QA_PASSED",
                commit_sha=sha,
                payload={"verdict": "PASSED", "checked_sha": sha, "findings": []},
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )
        self.assertEqual(ev_ctx.exception.code, "QA_EVIDENCE_PENDING")

        # Dirty worktree even with valid evidence -> QA_CHECKOUT_MISMATCH
        self._record_codex_qa_evidence(tid, qa_aid, "p01-qa-guard-01", "gpt-6.3-astra", "high")
        (wt_qa.worktree_path / "stray.txt").write_text("dirty", encoding="utf-8")
        with self.assertRaises(EngineError) as dirty_ctx:
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=qa_aid,
                dispatch_id="p01-qa-guard-01",
                report_id="rep-dirty",
                event_type="QA_PASSED",
                commit_sha=sha,
                payload={"verdict": "PASSED", "checked_sha": sha, "findings": []},
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )
        self.assertEqual(dirty_ctx.exception.code, "QA_CHECKOUT_MISMATCH")


if __name__ == "__main__":
    unittest.main()
