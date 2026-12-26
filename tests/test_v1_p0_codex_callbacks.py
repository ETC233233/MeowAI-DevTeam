"""P0-1 tests: AC-01 Codex worktree auto-commit/SUBMITTED + AC-02 structured QA verdict."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.applications import Starlette

from meowteam.v1.codex_adapter import CodexCliAdapter, CodexWakeStore
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.hub_routes import build_v1_engine_routes, parse_codex_qa_verdict
from meowteam.v1.orchestrator import V1Orchestrator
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

    def _write_task(self) -> dict:
        return self.engine.create_task(
            actor="leader",
            objective="Add multiply to calc.py",
            repo_ref="demo-repo",
            base_sha=self.base_sha,
            verify_cmd_id="test_calc",
        )

    def _prepare_candidate(self) -> tuple[dict, Path]:
        tid = self._write_task()["task_id"]
        disp = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id=f"p01-impl-{tid}",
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
        self._record_codex_evidence(tid, aid, disp["attempt"]["dispatch_id"], "gpt-6.2-sol", "medium")
        return disp["attempt"], wt.worktree_path

    def _submit_candidate(self, attempt: dict, worktree_path: Path) -> dict:
        return self.engine.submit_codex_worktree(
            task_id=attempt["task_id"], attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
            report_id="rep-sub-01", evidence_ref="codex-exit://qa-01",
            submit_fn=lambda: self.wt_mgr.submit_attempt_worktree(
                repo_path=self.repo, worktree_path=worktree_path, base_sha=self.base_sha,
            ),
            payload={"execution_status": "submitted"},
        )

    def _produce_verified_candidate(self, *, verify: bool = True) -> tuple[str, str, str]:
        attempt, worktree_path = self._prepare_candidate()
        submitted = self._submit_candidate(attempt, worktree_path)["attempt"]
        tid, aid, sha = submitted["task_id"], submitted["attempt_id"], submitted["commit_sha"]
        if verify:
            ver = self.verifier.verify_and_record(
                engine=self.engine, repo_path=self.repo, task_id=tid, attempt_id=aid
            )
            self.assertEqual(ver["verification"].exit_code, 0)
        return tid, aid, sha

    def _record_codex_evidence(self, tid: str, aid: str, dispatch_id: str, model: str, effort: str) -> None:
        self.engine.record_attempt_param_evidence(
            task_id=tid,
            attempt_id=aid,
            dispatch_id=dispatch_id,
            observed_model=model,
            observed_effort=effort,
            evidence_ref=f"codex-rollout://fixture-{aid}#line=4",
            source="codex_cli_adapter",
        )
        cred = self.engine.issue_runner_stop_credential(
            adapter_id="codex_cli_adapter",
            task_id=tid,
            attempt_id=aid,
            dispatch_id=dispatch_id,
        )
        self.engine.record_attempt_stop_confirmation(
            attempt_id=aid,
            dispatch_id=dispatch_id,
            client_state="STOPPED",
            evidence_ref="codex-exit://qa-01",
            adapter_token=cred["adapter_token"],
        )

    def _dispatch_callback(
        self, *, tid, observed_model, effort, final_message, qa_sha=None, before_exit=None, dispatch_suffix="",
    ):
        sessions = self.root / "codex-sessions" / tid
        sessions.mkdir(parents=True, exist_ok=True)
        thread_id = "01999999-aaaa-bbbb-cccc-000000000001"

        def runner(cmd, *, cwd, **kwargs):
            if qa_sha is None:
                (Path(cwd) / "callback-change.txt").write_text("candidate change", encoding="utf-8")
            if observed_model:
                (sessions / f"rollout-{thread_id}.jsonl").write_text(json.dumps({
                    "type": "turn_context", "payload": {"model": observed_model, "effort": effort},
                }), encoding="utf-8")
            if before_exit:
                before_exit(self.engine.get_task(tid)["active_attempt_id"])
            events = [
                {"type": "thread.started", "thread_id": thread_id},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": final_message}},
                {"type": "turn.completed"},
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(map(json.dumps, events)), stderr="")

        adapter = CodexCliAdapter(
            engine=self.engine, state_store=CodexWakeStore(self.root / "wake.sqlite3"),
            codex_exe=self.root / "fixture-codex", sessions_dir=sessions, runner=runner,
        )
        orchestrator = V1Orchestrator(
            self.engine, worktrees_root=self.wt_root, evidence_root=self.ev_root,
            repo_paths={"demo-repo": self.repo},
            allowed_commands={"test_calc": (sys.executable, "-m", "unittest", "test_calc.py")},
        )
        app = Starlette(routes=build_v1_engine_routes(
            self.engine, resolve_auth=lambda _: ("fixture", None), owner_only=lambda *_: None,
            idem_regex=re.compile(r"[\w-]+"), orchestrator=orchestrator, codex_adapter=adapter,
        ))
        body = {"task_id": tid, "effort": effort, "client_entrypoint": "codex_cli_exec"}
        route = "/api/v1/engine/dispatch"
        if qa_sha:
            route = "/api/v1/engine/qa/dispatch"
            body.update(model="gpt-6.3-astra", target_commit_sha=qa_sha)
        else:
            body["model"] = "gpt-6.2-sol"

        async def dispatch_and_wait():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                res = await client.post(route, headers={"Idempotency-Key": f"callback-{tid}{dispatch_suffix}"}, json=body)
                self.assertEqual(res.status_code, 201, res.text)
                await asyncio.gather(*app.state.codex_bg_tasks)
                return res.json()["attempt"]["attempt_id"]

        return self.engine.get_attempt(asyncio.run(dispatch_and_wait()))

    def _cancel(self, att):
        return self.engine.request_cancel(
            actor="owner", task_id=att["task_id"], attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"], reason="fixture cancellation",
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
            attempt_id=qa_aid, dispatch_id="p01-qa-pass-01", workspace_path=str(wt_qa.worktree_path), base_sha=sha,
        )
        self._record_codex_evidence(tid, qa_aid, "p01-qa-pass-01", "gpt-6.3-astra", "high")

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
        # An adapter can correct evidence after a previous verdict. Neither a stale
        # pass nor an old Owner approval may override the new evidence state.
        original = self.engine.get_attempt(_aid)
        self.engine.record_attempt_param_evidence(
            attempt_id=_aid, dispatch_id=original["dispatch_id"], observed_model=None,
            observed_effort="medium", source="codex_cli_adapter",
        )
        self.assertFalse(self.engine.review_constraints(self.engine.get_task(tid))["passed"])
        current_task = self.engine.get_task(tid)
        with self.assertRaises(EngineError) as err:
            self.engine.approve_merge(actor="owner", task_id=tid, attempt_id=_aid, commit_sha=sha,
                evidence_ref=current_task["verified_evidence_ref"], merged_sha=sha, reason="fixture stale QA")
        self.assertEqual(err.exception.code, "QA_REQUIRED")

    def test_independent_model_labels_do_not_allow_the_same_native_codex_thread(self):
        tid, aid, sha = self._produce_verified_candidate()
        original = self.engine.get_attempt(aid)
        self.engine.record_attempt_param_evidence(
            attempt_id=aid, dispatch_id=original["dispatch_id"], observed_model="gpt-6.2-sol",
            observed_effort="medium", evidence_ref="codex-rollout://shared-native-thread#line=4",
            source="codex_cli_adapter",
        )
        qa = self.engine.dispatch_qa_review(actor="leader", task_id=tid, dispatch_id="same-native-thread",
            target_commit_sha=sha, model="gpt-6.3-astra", effort="high")["attempt"]
        wt = self.wt_mgr.prepare_attempt_worktree(repo_path=self.repo, task_id=tid, attempt_id=qa["attempt_id"], base_sha=sha)
        self.engine.set_attempt_workspace(attempt_id=qa["attempt_id"], dispatch_id=qa["dispatch_id"],
                                          workspace_path=str(wt.worktree_path), base_sha=sha)
        self._record_codex_evidence(tid, qa["attempt_id"], qa["dispatch_id"], "gpt-6.3-astra", "high")
        self.engine.record_attempt_param_evidence(attempt_id=qa["attempt_id"], dispatch_id=qa["dispatch_id"],
            observed_model="gpt-6.3-astra", observed_effort="high", evidence_ref="codex-rollout://shared-native-thread#line=18",
            source="codex_cli_adapter")
        with self.assertRaises(EngineError) as err:
            self.engine.receive_client_report(task_id=tid, attempt_id=qa["attempt_id"], dispatch_id=qa["dispatch_id"],
                report_id="misleading-pass", event_type="QA_PASSED", commit_sha=sha,
                payload={"verdict":"PASSED", "checked_sha":sha, "findings":[]}, source="codex_cli_adapter",
                worktree_manager=self.wt_mgr)
        self.assertEqual(err.exception.code, "SELF_REVIEW_FORBIDDEN")
        self.assertFalse(self.engine.review_constraints(self.engine.get_task(tid))["passed"])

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
            attempt_id=qa_aid, dispatch_id="p01-qa-fail-01", workspace_path=str(wt_qa.worktree_path), base_sha=sha,
        )
        self._record_codex_evidence(tid, qa_aid, "p01-qa-fail-01", "gpt-6.3-astra", "high")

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
            attempt_id=qa_aid, dispatch_id="p01-qa-guard-01", workspace_path=str(wt_qa.worktree_path), base_sha=sha,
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
        self._record_codex_evidence(tid, qa_aid, "p01-qa-guard-01", "gpt-6.3-astra", "high")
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

    def test_write_callback_requires_matched_execution_before_git_submission(self) -> None:
        for observed_model, expected in ((None, "UNKNOWN"), ("gpt-6.3-astra", "MISMATCH")):
            with self.subTest(status=expected):
                tid = self._write_task()["task_id"]
                att = self._dispatch_callback(tid=tid, observed_model=observed_model, effort="medium", final_message="done")
                self.assertEqual(att["param_verification_status"], expected)
                self.assertEqual(att["status"], "FAILED")
                self.assertIsNone(att["commit_sha"])
                self.assertEqual(_git(Path(att["workspace_path"]), "rev-parse", "HEAD"), self.base_sha)

        tid = self._write_task()["task_id"]
        att = self._dispatch_callback(tid=tid, observed_model="gpt-6.2-sol", effort="medium", final_message="done")
        self.assertEqual(att["status"], "VERIFIED")
        self.assertNotEqual(att["commit_sha"], self.base_sha)

    def test_submit_transaction_requires_trusted_execution_evidence(self) -> None:
        tid = self._write_task()["task_id"]
        att = self.engine.dispatch_attempt(
            actor="leader", task_id=tid, dispatch_id="unverified-write",
            model="gpt-6.2-sol", effort="medium", client_entrypoint="codex_cli_exec",
        )["attempt"]
        with self.assertRaises(EngineError) as ctx:
            self.engine.receive_client_report(
                task_id=tid, attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                report_id="unverified", event_type="SUBMITTED", commit_sha=self.base_sha,
                payload={"param_verification_status": "MATCHED", "observed_model": "gpt-6.2-sol"},
                source="codex_cli_adapter",
            )
        self.assertEqual(ctx.exception.code, "EXECUTOR_EVIDENCE_MISMATCH")

    def test_qa_rejects_legacy_candidates_with_untrusted_or_same_actual_executor(self) -> None:
        tid, aid, sha = self._produce_verified_candidate()
        dispatch_id = self.engine.get_attempt(aid)["dispatch_id"]
        for index, (observed, expected) in enumerate((
            (None, "EXECUTOR_EVIDENCE_MISMATCH"),
            ("gpt-6-luna", "EXECUTOR_EVIDENCE_MISMATCH"),
            ("gpt-6.3-astra", "SELF_REVIEW_FORBIDDEN"),
        )):
            with self.subTest(observed=observed):
                self.engine.record_attempt_param_evidence(
                    attempt_id=aid, dispatch_id=dispatch_id, observed_model=observed, observed_effort="medium",
                    source="codex_cli_adapter",
                )
                att = self._dispatch_callback(
                    tid=tid, observed_model="gpt-6.3-astra", effort="high", qa_sha=sha,
                    final_message=f'```json\n{{"verdict":"PASS","checked_sha":"{sha}","findings":[]}}\n```',
                    dispatch_suffix=str(index),
                )
                self.assertEqual(att["status"], "CANCELLED")
                self.assertIn(expected, att["failure_reason"])
                self.assertFalse(self.engine.review_constraints(self.engine.get_task(tid))["passed"])

    def test_worktree_checks_backlink_and_repository_identity(self) -> None:
        checkout = self.wt_mgr.prepare_attempt_worktree(
            repo_path=self.repo, task_id="task", attempt_id="allocated", base_sha=self.base_sha,
        ).worktree_path
        repo_git_dir = str(self.repo.resolve() / ".git")
        self.assertTrue(self.wt_mgr.review_matches(str(checkout), self.base_sha, repo_git_dir=repo_git_dir))
        other_repo = self.root / "other-repo"
        _git(self.root, "clone", str(self.repo), str(other_repo))
        self.assertFalse(self.wt_mgr.review_matches(str(checkout), self.base_sha, repo_git_dir=str(other_repo / ".git")))
        with self.assertRaises(WorktreeError) as wrong_repo:
            self.wt_mgr.submit_attempt_worktree(repo_path=other_repo, worktree_path=checkout, base_sha=self.base_sha)
        self.assertEqual(wrong_repo.exception.code, "WORKTREE_IDENTITY_MISMATCH")

        admin = Path(_git(checkout, "rev-parse", "--absolute-git-dir"))
        backlink = admin / "gitdir"
        backlink.write_text(str(self.repo / ".git") + "\n", encoding="utf-8")
        self.assertFalse(self.wt_mgr.review_matches(str(checkout), self.base_sha, repo_git_dir=repo_git_dir))
        (checkout / "change.txt").write_text("candidate change", encoding="utf-8")
        with self.assertRaises(WorktreeError) as wrong_path:
            self.wt_mgr.submit_attempt_worktree(repo_path=self.repo, worktree_path=checkout, base_sha=self.base_sha)
        self.assertEqual(wrong_path.exception.code, "WORKTREE_IDENTITY_MISMATCH")
        self.assertEqual(_git(self.repo, "rev-parse", "main"), self.base_sha)

    def test_qa_checkout_is_bound_to_the_allocated_attempt(self) -> None:
        tid, _, sha = self._produce_verified_candidate()

        def replace_workspace(aid):
            spare = WorktreeManager(self.wt_root / "attempts").prepare_attempt_worktree(
                repo_path=self.repo, task_id=tid, attempt_id="spare", base_sha=sha,
            )
            with self.engine._tx() as conn:
                conn.execute("UPDATE attempts SET workspace_path=? WHERE attempt_id=?", (str(spare.worktree_path), aid))

        att = self._dispatch_callback(
            tid=tid, observed_model="gpt-6.3-astra", effort="high", qa_sha=sha, before_exit=replace_workspace,
            final_message=f'```json\n{{"verdict":"PASS","checked_sha":"{sha}","findings":[]}}\n```',
        )
        self.assertEqual(att["status"], "CANCELLED")
        self.assertIn("QA_CHECKOUT_MISMATCH", att["failure_reason"])

    def test_oversized_conflicting_qa_message_pauses_without_parsing(self) -> None:
        tid, _, sha = self._produce_verified_candidate()
        passed = f'\n```json\n{{"verdict":"PASS","checked_sha":"{sha}","findings":[]}}\n```'
        failed = f'\n```json\n{{"verdict":"FAIL","checked_sha":"{sha}","findings":["regression"]}}\n```'
        message = "x" * (12000 - len(passed)) + passed + failed
        self.assertGreater(len(message), 12000)
        self.assertEqual(parse_codex_qa_verdict(message[:12000], sha)["verdict"], "PASS")
        with self.assertRaises(ValueError):
            parse_codex_qa_verdict(message, sha)

        with patch("meowteam.v1.hub_routes.parse_codex_qa_verdict") as parse:
            att = self._dispatch_callback(
                tid=tid, observed_model="gpt-6.3-astra", effort="high", qa_sha=sha, final_message=message,
            )
        parse.assert_not_called()
        self.assertEqual(att["status"], "CANCELLED")
        self.assertIn("truncated", att["failure_reason"])
        self.assertFalse(self.engine.review_constraints(self.engine.get_task(tid))["passed"])

        att = self._dispatch_callback(
            tid=tid, observed_model="gpt-6.3-astra", effort="high", qa_sha=sha,
            final_message=message[:12000], dispatch_suffix="-boundary",
        )
        self.assertEqual(att["status"], "VERIFIED")
        self.assertTrue(self.engine.review_constraints(self.engine.get_task(tid))["passed"])

    def test_write_callback_rechecks_cancellation_and_lease_before_git_submission(self) -> None:
        def expire(aid):
            with self.engine._tx() as conn:
                conn.execute("UPDATE attempts SET lease_expires_at=? WHERE attempt_id=?", (self.engine._now(), aid))

        for update in (lambda aid: self._cancel(self.engine.get_attempt(aid)), expire):
            tid = self._write_task()["task_id"]
            with patch.object(WorktreeManager, "submit_attempt_worktree", autospec=True) as submit:
                att = self._dispatch_callback(
                    tid=tid, observed_model="gpt-6.2-sol", effort="medium", final_message="done", before_exit=update,
                )
            submit.assert_not_called()
            self.assertIsNone(att["commit_sha"])
            self.assertEqual(att["status"], "DISPATCHING")
            self.assertIsNone(self.engine.get_task(tid)["verified_attempt_id"])
            self.engine.fail_attempt(
                attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], reason="fixture cleanup", source="test",
            )

    def test_transaction_rejects_cancellation_or_expiry_after_preflight(self) -> None:
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                tid = self._write_task()["task_id"]
                att = self.engine.dispatch_attempt(
                    actor="leader", task_id=tid, dispatch_id=f"racing-submit-{cancelled}",
                    model="gpt-6.2-sol", effort="medium", client_entrypoint="codex_cli_exec",
                )["attempt"]
                ids = dict(task_id=tid, attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"])
                self._record_codex_evidence(tid, att["attempt_id"], att["dispatch_id"], "gpt-6.2-sol", "medium")
                self.engine.require_codex_write_submission(**ids)
                if cancelled:
                    self._cancel(att)
                else:
                    with self.engine._tx() as conn:
                        conn.execute("UPDATE attempts SET lease_expires_at=? WHERE attempt_id=?",
                                     (self.engine._now(), att["attempt_id"]))
                with self.assertRaises(EngineError) as ctx:
                    self.engine.receive_client_report(
                        **ids, report_id="late-submit", event_type="SUBMITTED", commit_sha=self.base_sha,
                        source="codex_cli_adapter",
                    )
                self.assertEqual(ctx.exception.code, "INVALID_STATE")
                self.assertIsNone(self.engine.get_attempt(att["attempt_id"])["commit_sha"])
                self.engine.fail_attempt(
                    attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], reason="fixture cleanup", source="test",
                )

    def test_managed_git_submission_serializes_with_cancellation(self) -> None:
        for cancel_first in (True, False):
            with self.subTest(cancel_first=cancel_first):
                att, worktree_path = self._prepare_candidate()
                aid = att["attempt_id"]
                first_paused, second_waiting, resume = threading.Event(), threading.Event(), threading.Event()
                attempt_lock, tx, run_git = self.engine._attempt_lock, self.engine._tx, self.wt_mgr._run_git

                def pause_first():
                    first_paused.set()
                    self.assertTrue(resume.wait(20), "first operation did not resume")

                @contextmanager
                def observe_lock(attempt_id):
                    lock = attempt_lock(attempt_id)
                    if not lock.acquire(blocking=False):
                        second_waiting.set()
                        lock.acquire()
                    try:
                        yield
                    finally:
                        lock.release()

                @contextmanager
                def pause_before_cancel_transaction():
                    if cancel_first and not first_paused.is_set():
                        pause_first()
                    with tx() as conn:
                        yield conn

                def pause_after_git_add(directory, *args, **kwargs):
                    result = run_git(directory, *args, **kwargs)
                    if not cancel_first and args[0] == "add":
                        pause_first()
                    return result

                with (
                    patch.object(self.engine, "_attempt_lock", side_effect=observe_lock),
                    patch.object(self.engine, "_tx", side_effect=pause_before_cancel_transaction),
                    patch.object(self.wt_mgr, "_run_git", side_effect=pause_after_git_add),
                    ThreadPoolExecutor(max_workers=3) as workers,
                ):
                    try:
                        if cancel_first:
                            cancel = workers.submit(self._cancel, att)
                        else:
                            submit = workers.submit(self._submit_candidate, att, worktree_path)
                        self.assertTrue(first_paused.wait(10), "first operation did not reach the gate")
                        if cancel_first:
                            submit = workers.submit(self._submit_candidate, att, worktree_path)
                        else:
                            cancel = workers.submit(self._cancel, att)
                        self.assertTrue(second_waiting.wait(10), "second operation did not wait for the attempt lock")
                        if not cancel_first:
                            staged = _git(worktree_path, "diff", "--cached", "--name-only").splitlines()
                            self.assertIn("calc.py", staged)
                            current = workers.submit(self.engine.get_attempt, aid).result(timeout=5)
                            self.assertEqual(current["status"], "DISPATCHING")
                    finally:
                        resume.set()

                    cancelled = cancel.result(timeout=15)
                    if cancel_first:
                        with self.assertRaises(EngineError) as ctx:
                            submit.result(timeout=15)
                        self.assertEqual(ctx.exception.code, "INVALID_STATE")
                        self.assertEqual(cancelled["outcome"], "CANCEL_REQUESTED")
                        self.assertIsNone(cancelled["attempt"]["commit_sha"])
                        self.assertEqual(_git(worktree_path, "rev-list", "--count", f"{self.base_sha}..HEAD"), "0")
                        self.engine.fail_attempt(
                            attempt_id=aid, dispatch_id=att["dispatch_id"], reason="fixture cleanup", source="test",
                        )
                    else:
                        submitted = submit.result(timeout=15)
                        self.assertEqual(submitted["outcome"], "RECORDED")
                        self.assertEqual(submitted["attempt"]["status"], "SUBMITTED")
                        self.assertEqual(cancelled["outcome"], "CANCELLED")
                        sha = _git(worktree_path, "rev-parse", "HEAD")
                        self.assertNotEqual(sha, self.base_sha)
                        self.assertEqual(cancelled["attempt"]["commit_sha"], sha)
                        self.assertIsNone(self.engine.get_task(att["task_id"])["active_attempt_id"])
                        events = [e["event_type"] for e in self.engine.list_events(task_id=att["task_id"])]
                        self.assertEqual(events[-3:], ["client.submitted", "attempt.cancel_requested", "attempt.cancelled"])

    def test_cancel_submitted_blocks_verification_and_allows_redispatch(self) -> None:
        tid, aid, sha = self._produce_verified_candidate(verify=False)
        cancelled = self._cancel(self.engine.get_attempt(aid))
        self.assertEqual(cancelled["outcome"], "CANCELLED")
        att = self.engine.get_attempt(aid)
        self.assertEqual(att["status"], "CANCELLED")
        self.assertTrue(att["cancel_requested"])
        self.assertEqual(att["failure_reason"], "fixture cancellation")
        self.assertIsNone(self.engine.get_task(tid)["active_attempt_id"])
        events = self.engine.list_events(task_id=tid)[-2:]
        self.assertEqual([e["event_type"] for e in events], ["attempt.cancel_requested", "attempt.cancelled"])
        for event in events:
            self.assertEqual(event["payload_summary"], {
                "previous_status": "SUBMITTED", "reason": "fixture cancellation", "slot_released": True,
            })
        with self.assertRaises(EngineError) as ctx:
            self.engine.record_verification(
                actor="verifier", task_id=tid, attempt_id=aid, commit_sha=sha,
                verify_cmd_id="test_calc", exit_code=0, evidence_ref="test://late-verification",
            )
        self.assertEqual(ctx.exception.code, "INVALID_STATE")
        self.assertIsNone(self.engine.get_task(tid)["verified_attempt_id"])
        new_attempt = self.engine.dispatch_attempt(
            actor="leader", task_id=tid, dispatch_id="retry-after-cancel", model="gpt-6.2-sol",
            effort="medium", client_entrypoint="codex_cli_exec",
        )["attempt"]
        self.assertNotEqual(new_attempt["attempt_id"], aid)
        self.assertEqual(self.engine.get_task(tid)["active_attempt_id"], new_attempt["attempt_id"])

    def test_write_callback_keeps_execution_lease_at_599_seconds(self) -> None:
        start = self.engine._now()
        now = start

        def finish_near_timeout(aid):
            nonlocal now
            now = start + 599.0
            self.assertGreaterEqual(self.engine.get_attempt(aid)["lease_expires_at"], start + 900.0)
            self.assertEqual(self.engine.reconcile_timeouts(), [])

        with patch.object(self.engine, "_clock", lambda: now):
            att = self._dispatch_callback(
                tid=self._write_task()["task_id"], observed_model="gpt-6.2-sol", effort="medium",
                final_message="done", before_exit=finish_near_timeout,
            )
        self.assertEqual(now, start + 599.0)
        self.assertEqual(att["status"], "VERIFIED")
        self.assertNotEqual(att["commit_sha"], self.base_sha)

    def test_submitted_verification_survives_execution_lease_expiry(self) -> None:
        tid, aid, sha = self._produce_verified_candidate(verify=False)
        att = self.engine.get_attempt(aid)
        self.assertEqual(att["status"], "SUBMITTED")
        with patch.object(self.engine, "_clock", lambda: att["lease_expires_at"] + 1):
            self.assertEqual(self.engine.reconcile_timeouts(), [])
            result = self.verifier.verify_and_record(engine=self.engine, repo_path=self.repo, task_id=tid, attempt_id=aid)
        self.assertEqual(result["attempt"]["status"], "VERIFIED")
        self.assertEqual(result["task"]["verified_commit_sha"], sha)

    def test_managed_git_submission_serializes_with_handoff_cancellation(self) -> None:
        for handoff_first in (True, False):
            with self.subTest(handoff_first=handoff_first):
                att, worktree_path = self._prepare_candidate()
                aid = att["attempt_id"]
                first_paused, second_waiting, resume = threading.Event(), threading.Event(), threading.Event()
                attempt_lock, tx, run_git = self.engine._attempt_lock, self.engine._tx, self.wt_mgr._run_git

                def pause_first():
                    first_paused.set()
                    self.assertTrue(resume.wait(20), "first operation did not resume")

                def trigger_handoff():
                    return self.engine.request_handoff(
                        actor="leader",
                        task_id=att["task_id"],
                        from_attempt_id=aid,
                        trigger_reason="CONTEXT_LIMIT",
                        next_step="continue from verified checkpoint",
                    )

                @contextmanager
                def observe_lock(attempt_id):
                    lock = attempt_lock(attempt_id)
                    if not lock.acquire(blocking=False):
                        second_waiting.set()
                        lock.acquire()
                    try:
                        yield
                    finally:
                        lock.release()

                @contextmanager
                def pause_before_handoff_transaction():
                    if handoff_first and not first_paused.is_set():
                        pause_first()
                    with tx() as conn:
                        yield conn

                def pause_after_git_add(directory, *args, **kwargs):
                    result = run_git(directory, *args, **kwargs)
                    if not handoff_first and args[0] == "add":
                        pause_first()
                    return result

                with (
                    patch.object(self.engine, "_attempt_lock", side_effect=observe_lock),
                    patch.object(self.engine, "_tx", side_effect=pause_before_handoff_transaction),
                    patch.object(self.wt_mgr, "_run_git", side_effect=pause_after_git_add),
                    ThreadPoolExecutor(max_workers=3) as workers,
                ):
                    try:
                        if handoff_first:
                            handoff = workers.submit(trigger_handoff)
                        else:
                            submit = workers.submit(self._submit_candidate, att, worktree_path)
                        self.assertTrue(first_paused.wait(10), "first operation did not reach the gate")
                        if handoff_first:
                            submit = workers.submit(self._submit_candidate, att, worktree_path)
                        else:
                            handoff = workers.submit(trigger_handoff)
                        self.assertTrue(second_waiting.wait(10), "second operation did not wait for the attempt lock")
                        if not handoff_first:
                            staged = _git(worktree_path, "diff", "--cached", "--name-only").splitlines()
                            self.assertIn("calc.py", staged)
                            current = workers.submit(self.engine.get_attempt, aid).result(timeout=5)
                            self.assertEqual(current["status"], "DISPATCHING")
                    finally:
                        resume.set()

                    handoff_res = handoff.result(timeout=15)
                    self.assertEqual(handoff_res["handoff"]["status"], "PENDING_RECONCILE")
                    if handoff_first:
                        with self.assertRaises(EngineError) as ctx:
                            submit.result(timeout=15)
                        self.assertEqual(ctx.exception.code, "INVALID_STATE")
                        updated_att = self.engine.get_attempt(aid)
                        self.assertEqual(updated_att["status"], "RECONCILING")
                        self.assertTrue(updated_att["cancel_requested"])
                        self.assertIsNone(updated_att["commit_sha"])
                        self.assertEqual(_git(worktree_path, "rev-list", "--count", f"{self.base_sha}..HEAD"), "0")
                        self.engine.resolve_reconciliation(
                            attempt_id=aid, dispatch_id=att["dispatch_id"], observed_status="CANCELLED",
                            reason="fixture cleanup", source="test",
                        )
                    else:
                        submitted = submit.result(timeout=15)
                        self.assertEqual(submitted["outcome"], "RECORDED")
                        self.assertEqual(submitted["attempt"]["status"], "SUBMITTED")
                        sha = _git(worktree_path, "rev-parse", "HEAD")
                        self.assertNotEqual(sha, self.base_sha)
                        self.assertEqual(handoff_res["handoff"]["candidate_commit_sha"], sha)
                        self.assertEqual(self.engine.get_attempt(aid)["status"], "SUBMITTED")
                        self.engine.request_cancel(
                            actor="owner", task_id=att["task_id"], attempt_id=aid,
                            dispatch_id=att["dispatch_id"], reason="fixture cleanup",
                        )


if __name__ == "__main__":
    unittest.main()
