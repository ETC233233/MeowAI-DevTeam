"""Offline test suite for MeowAI 1.1 P0-2: Outbox, PipelineScheduler, Scope Guard,
Bounded Auto-Rework, Crash Recovery, SSE, Instant Await, and wait_task CLI."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.unified import build_hub
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.mcp_v1 import CockpitHubClient, build_v1_mcp
from meowteam.v1.orchestrator import V1Orchestrator
from meowteam.v1.scheduler import (
    PipelineScheduler,
    check_commit_scope,
    escalate_effort,
    is_non_reasoning_failure,
)
from meowteam.v1.wait_task import wait_for_tasks


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@meowai.local")
    _git(repo, "config", "user.name", "MeowAI Test")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "secrets.txt").write_text("do-not-touch\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import unittest\nimport app\n\nclass T(unittest.TestCase):\n"
        "    def test_val(self):\n        self.assertEqual(app.VALUE, 2)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


class TestP02SchedulerCore(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.base_sha = _init_git_repo(self.repo)
        self.db_path = self.root / "v1.db"
        self.wt_root = self.root / "worktrees"
        self.ev_root = self.root / "evidence"
        self.engine = V1ControlEngine(self.db_path, enable_codex_dispatch=True, enable_flagship_models=True)
        self.engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1)
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1)
        self.orchestrator = V1Orchestrator(
            engine=self.engine,
            worktrees_root=self.wt_root,
            evidence_root=self.ev_root,
            repo_paths={"demo": self.repo, str(self.repo): self.repo},
            allowed_commands={
                "py_test": (sys.executable, "-m", "unittest", "test_app.py"),
            },
        )
        self.wt_mgr = self.orchestrator.worktree_manager

    def tearDown(self) -> None:
        self.engine.close()
        self._tmp.cleanup()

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
            evidence_ref=f"codex-exit://{aid}",
            adapter_token=cred["adapter_token"],
        )

    def _make_commit(self, *, filename: str, content: str, message: str) -> str:
        wt_path = self.root / f"tmp-commit-{abs(hash((filename, content, message))) % 100000}"
        _git(self.repo, "worktree", "add", "--detach", str(wt_path), self.base_sha)
        try:
            (wt_path / filename).write_text(content, encoding="utf-8")
            _git(wt_path, "add", filename)
            _git(wt_path, "commit", "-m", message)
            return _git(wt_path, "rev-parse", "HEAD")
        finally:
            _git(self.repo, "worktree", "remove", "--force", str(wt_path))

    def test_helpers_effort_and_non_reasoning(self) -> None:
        self.assertEqual(escalate_effort("low"), "medium")
        self.assertEqual(escalate_effort("medium"), "high")
        self.assertEqual(escalate_effort("high"), "high")
        self.assertEqual(escalate_effort("xhigh"), "xhigh")
        self.assertTrue(is_non_reasoning_failure("QUOTA_EXHAUSTED"))
        self.assertTrue(is_non_reasoning_failure("SCOPE_VIOLATION: outside"))
        self.assertFalse(is_non_reasoning_failure("AssertionError: 1 != 2"))

    def test_task_preapproval_defaults(self) -> None:
        legacy = self.engine.create_task(actor="owner", objective="legacy task")
        self.assertEqual(legacy["lane"], "L1_STANDARD")
        self.assertEqual(legacy["preapproved_reviewer_model"], "")
        self.assertEqual(legacy["max_auto_reworks"], 0)

        pre = self.engine.create_task(
            actor="leader",
            objective="preapproved task",
            lane="L2_HIGH_RISK",
            preapproved_reviewer_model="gpt-6.3-astra",
            preapproved_reviewer_effort="high",
            in_scope_paths=["app.py"],
            out_of_scope_paths=["secrets.txt"],
        )
        self.assertEqual(pre["lane"], "L2_HIGH_RISK")
        self.assertEqual(pre["preapproved_reviewer_model"], "gpt-6.3-astra")
        self.assertEqual(pre["preapproved_reviewer_effort"], "high")
        self.assertEqual(pre["max_auto_reworks"], 1)
        self.assertEqual(pre["in_scope_paths"], ["app.py"])
        self.assertEqual(pre["out_of_scope_paths"], ["secrets.txt"])

        for bad_path in ("../escape.py", "C:/Windows/win.ini", "a/../b.py"):
            with self.assertRaises(EngineError) as ctx:
                self.engine.create_task(actor="leader", objective="bad scope", in_scope_paths=[bad_path])
            self.assertEqual(ctx.exception.code, "INVALID_REQUEST")

    async def test_unattended_pipeline_verify_auto_qa_and_instant_await(self) -> None:
        task = self.engine.create_task(
            actor="leader",
            objective="Set VALUE to 2",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="py_test",
            preapproved_reviewer_model="gpt-6.3-astra",
            preapproved_reviewer_effort="high",
            in_scope_paths=["app.py"],
            out_of_scope_paths=["secrets.txt"],
        )
        tid = task["task_id"]
        dispatched = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id="disp-dev-0001",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        dev_aid = dispatched["attempt"]["attempt_id"]
        good_sha = self._make_commit(filename="app.py", content="VALUE = 2\n", message="fix value")

        refresh_calls: list[str] = []
        orig_refresh = self.engine.refresh_for_dispatch

        async def _spy_refresh(model_id: str) -> None:
            refresh_calls.append(model_id)
            await orig_refresh(model_id)

        self.engine.refresh_for_dispatch = _spy_refresh  # type: ignore[method-assign]

        qa_calls: list[dict] = []

        async def _fake_auto_qa(**kwargs):
            qa_calls.append(kwargs)
            qa_res = self.engine.dispatch_qa_review(
                actor="scheduler",
                task_id=kwargs["task"]["task_id"],
                dispatch_id=kwargs["dispatch_id"],
                target_commit_sha=kwargs["commit_sha"],
                model=kwargs["reviewer_model"],
                effort=kwargs["reviewer_effort"],
                lease_seconds=300.0,
            )
            if qa_res["outcome"] == "ALREADY_ACCEPTED":
                return qa_res
            qa_att = qa_res["attempt"]
            self.orchestrator.prepare_worktree_for_attempt(
                task=kwargs["task"], attempt=qa_att, checkout_sha=kwargs["commit_sha"],
            )
            self._record_codex_evidence(
                tid, qa_att["attempt_id"], qa_att["dispatch_id"], qa_att["model_id"], qa_att["effort"]
            )
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=qa_att["attempt_id"],
                dispatch_id=qa_att["dispatch_id"],
                report_id=f"qa-rep-{qa_att['attempt_id']}",
                event_type="QA_PASSED",
                payload={"verdict": "PASSED", "checked_sha": kwargs["commit_sha"], "findings": []},
                commit_sha=kwargs["commit_sha"],
                evidence_ref="qa://passed",
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )
            return qa_res

        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orchestrator,
            auto_qa_dispatcher=_fake_auto_qa,
            fallback_poll_seconds=2.0,
            enable_toast=False,
        )
        sched.start(reclaim_on_startup=True)
        try:
            waiter = asyncio.create_task(sched.await_tasks([tid], timeout_s=15.0))
            await asyncio.sleep(0.05)

            self._record_codex_evidence(tid, dev_aid, "disp-dev-0001", "gpt-6.2-sol", "medium")
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=dev_aid,
                dispatch_id="disp-dev-0001",
                report_id="rep-dev-0001",
                event_type="SUBMITTED",
                payload={"summary": "updated app.py"},
                commit_sha=good_sha,
                evidence_ref="codex://done",
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )

            settled = await waiter
            self.assertFalse(settled["timed_out"])
            self.assertEqual(settled["settled_task_ids"], [tid])
            self.assertEqual(settled["tasks"][tid]["settled_reason"], "QA_PASSED")
            # Hard invariant: NEVER auto-merge!
            self.assertEqual(self.engine.get_task(tid)["status"], "VERIFIED")
            self.assertEqual(len(qa_calls), 1)
            self.assertEqual(qa_calls[0]["reviewer_model"], "gpt-6.3-astra")
            self.assertEqual(qa_calls[0]["reviewer_effort"], "high")
            self.assertIn("gpt-6.3-astra", refresh_calls)
        finally:
            await sched.stop()

    async def test_ac03_bounded_single_rework_effort_escalation_and_fuse(self) -> None:
        task = self.engine.create_task(
            actor="leader",
            objective="Fix value with bounded 1x rework",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="py_test",
            preapproved_reviewer_model="gpt-6.3-astra",
            max_auto_reworks=1,
        )
        tid = task["task_id"]
        d1 = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id="disp-ac03-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        a1 = d1["attempt"]["attempt_id"]
        bad_sha_1 = self._make_commit(filename="app.py", content="VALUE = 99\n", message="still wrong 1")
        bad_sha_2 = self._make_commit(filename="app.py", content="VALUE = 100\n", message="still wrong 2")

        rework_invocations: list[dict] = []

        async def _fake_rework(**kwargs):
            rework_invocations.append(kwargs)
            d2 = self.engine.dispatch_attempt(
                actor="scheduler",
                task_id=tid,
                dispatch_id=kwargs["dispatch_id"],
                model=kwargs["dev_attempt"]["model_id"],
                effort=kwargs["next_effort"],
                client_entrypoint="codex_cli_exec",
            )
            a2 = d2["attempt"]["attempt_id"]
            # Second attempt also fails tests -> should trip the 1x rework fuse!
            self._record_codex_evidence(
                tid, a2, kwargs["dispatch_id"], kwargs["dev_attempt"]["model_id"], kwargs["next_effort"]
            )
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=a2,
                dispatch_id=kwargs["dispatch_id"],
                report_id=f"rep-{a2}",
                event_type="SUBMITTED",
                payload={"summary": "rework attempt"},
                commit_sha=bad_sha_2,
                evidence_ref="codex://rework-done",
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )
            return d2

        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orchestrator,
            auto_rework_dispatcher=_fake_rework,
            fallback_poll_seconds=2.0,
            enable_toast=False,
        )
        sched.start(reclaim_on_startup=True)
        try:
            waiter = asyncio.create_task(sched.await_tasks([tid], timeout_s=15.0))
            await asyncio.sleep(0.05)

            self._record_codex_evidence(tid, a1, "disp-ac03-01", "gpt-6.2-sol", "medium")
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=a1,
                dispatch_id="disp-ac03-01",
                report_id="rep-ac03-01",
                event_type="SUBMITTED",
                payload={"summary": "first attempt"},
                commit_sha=bad_sha_1,
                evidence_ref="codex://done1",
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )

            settled = await waiter
            self.assertFalse(settled["timed_out"])
            self.assertEqual(settled["tasks"][tid]["settled_reason"], "PIPELINE_ESCALATED")
            self.assertEqual(settled["tasks"][tid]["escalation"]["code"], "REWORK_FUSE_TRIPPED")
            # Exactly 1 auto-rework was dispatched, with effort bumped medium -> high
            self.assertEqual(len(rework_invocations), 1)
            self.assertEqual(rework_invocations[0]["next_effort"], "high")
            self.assertEqual(self.engine.get_task(tid)["auto_rework_count"], 1)
        finally:
            await sched.stop()

    async def test_scope_guard_fails_closed_and_escalates_without_rework(self) -> None:
        task = self.engine.create_task(
            actor="leader",
            objective="Only touch app.py",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="py_test",
            preapproved_reviewer_model="gpt-6.3-astra",
            max_auto_reworks=1,
            in_scope_paths=["app.py"],
            out_of_scope_paths=["secrets.txt"],
        )
        tid = task["task_id"]
        d1 = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id="disp-scope-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        a1 = d1["attempt"]["attempt_id"]
        bad_scope_sha = self._make_commit(filename="secrets.txt", content="leaked\n", message="touched secret")

        ok, violations, changed = check_commit_scope(
            repo_path=self.repo,
            base_sha=self.base_sha,
            commit_sha=bad_scope_sha,
            in_scope_paths=["app.py"],
            out_of_scope_paths=["secrets.txt"],
        )
        self.assertFalse(ok)
        self.assertEqual(changed, ["secrets.txt"])
        self.assertTrue(violations)

        rework_called = False

        async def _should_not_rework(**kwargs):
            nonlocal rework_called
            rework_called = True
            return {}

        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orchestrator,
            auto_rework_dispatcher=_should_not_rework,
            fallback_poll_seconds=2.0,
            enable_toast=False,
        )
        sched.start(reclaim_on_startup=True)
        try:
            waiter = asyncio.create_task(sched.await_tasks([tid], timeout_s=15.0))
            await asyncio.sleep(0.05)

            self._record_codex_evidence(tid, a1, "disp-scope-01", "gpt-6.2-sol", "medium")
            self.engine.receive_client_report(
                task_id=tid,
                attempt_id=a1,
                dispatch_id="disp-scope-01",
                report_id="rep-scope-01",
                event_type="SUBMITTED",
                payload={"summary": "edited forbidden file"},
                commit_sha=bad_scope_sha,
                evidence_ref="codex://scope",
                source="codex_cli_adapter",
                worktree_manager=self.wt_mgr,
            )

            settled = await waiter
            self.assertFalse(settled["timed_out"])
            self.assertEqual(settled["tasks"][tid]["settled_reason"], "PIPELINE_ESCALATED")
            self.assertEqual(settled["tasks"][tid]["escalation"]["code"], "SCOPE_VIOLATION")
            self.assertFalse(rework_called)
            self.assertEqual(self.engine.get_task(tid)["auto_rework_count"], 0)
            self.assertEqual(self.engine.get_attempt(a1)["status"], "FAILED")
        finally:
            await sched.stop()

    async def test_ac04_crash_recovery_reclaims_processing_without_duplicate_qa(self) -> None:
        task = self.engine.create_task(
            actor="leader",
            objective="Recover crash cleanly",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="py_test",
            preapproved_reviewer_model="gpt-6.3-astra",
        )
        tid = task["task_id"]
        d1 = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id="disp-crash-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        a1 = d1["attempt"]["attempt_id"]
        good_sha = self._make_commit(filename="app.py", content="VALUE = 2\n", message="good fix")
        self._record_codex_evidence(tid, a1, "disp-crash-01", "gpt-6.2-sol", "medium")
        self.engine.receive_client_report(
            task_id=tid,
            attempt_id=a1,
            dispatch_id="disp-crash-01",
            report_id="rep-crash-01",
            event_type="SUBMITTED",
            payload={},
            commit_sha=good_sha,
            evidence_ref="codex://ok",
            source="codex_cli_adapter",
            worktree_manager=self.wt_mgr,
        )
        # Verify directly so VERIFY_PASSED is enqueued, then claim it and simulate crash
        self.orchestrator.auto_verify_on_submitted(
            task_id=tid,
            attempt_id=a1,
            report_result={"status": "RECORDED", "attempt": self.engine.get_attempt(a1)},
            event_type="SUBMITTED",
        )
        claimed = self.engine.claim_pending_outbox(limit=10)
        self.assertTrue(any(c["event_type"] == "VERIFY_PASSED" for c in claimed))
        # All claimed rows are now stuck in PROCESSING (simulating abrupt process crash)
        processing = self.engine.list_pipeline_outbox(task_id=tid, status="PROCESSING")
        self.assertTrue(len(processing) >= 1)

        qa_dispatches: list[str] = []

        async def _qa_dispatcher(**kwargs):
            res = self.engine.dispatch_qa_review(
                actor="scheduler",
                task_id=tid,
                dispatch_id=kwargs["dispatch_id"],
                target_commit_sha=kwargs["commit_sha"],
                model=kwargs["reviewer_model"],
                effort=kwargs["reviewer_effort"],
                lease_seconds=300.0,
            )
            if res["outcome"] == "ACCEPTED":
                qa_dispatches.append(res["attempt"]["attempt_id"])
            return res

        # Restart scheduler -> must reclaim PROCESSING rows and dispatch QA exactly once
        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orchestrator,
            auto_qa_dispatcher=_qa_dispatcher,
            fallback_poll_seconds=2.0,
            enable_toast=False,
        )
        sched.start(reclaim_on_startup=True)
        try:
            for _ in range(40):
                if qa_dispatches and not self.engine.has_pending_outbox(tid):
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(len(qa_dispatches), 1)
            # Re-enqueuing same VERIFY_PASSED with same idempotency_key is ignored
            self.engine.enqueue_pipeline_event(
                task_id=tid,
                attempt_id=a1,
                event_type="VERIFY_PASSED",
                idempotency_key=f"verify-passed-{a1}",
                payload={"commit_sha": good_sha},
            )
            await sched.process_once(limit=10)
            self.assertEqual(len(qa_dispatches), 1)
        finally:
            await sched.stop()

    async def test_auto_qa_quota_exhausted_escalates(self) -> None:
        task = self.engine.create_task(
            actor="leader",
            objective="Escalate when QA quota exhausted",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="py_test",
            preapproved_reviewer_model="gpt-6.3-astra",
        )
        tid = task["task_id"]
        d1 = self.engine.dispatch_attempt(
            actor="leader",
            task_id=tid,
            dispatch_id="disp-qblock-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        a1 = d1["attempt"]["attempt_id"]
        good_sha = self._make_commit(filename="app.py", content="VALUE = 2\n", message="good")
        self._record_codex_evidence(tid, a1, "disp-qblock-01", "gpt-6.2-sol", "medium")
        self.engine.receive_client_report(
            task_id=tid,
            attempt_id=a1,
            dispatch_id="disp-qblock-01",
            report_id="rep-qblock-01",
            event_type="SUBMITTED",
            payload={},
            commit_sha=good_sha,
            evidence_ref="codex://ok",
            source="codex_cli_adapter",
            worktree_manager=self.wt_mgr,
        )
        self.orchestrator.auto_verify_on_submitted(
            task_id=tid,
            attempt_id=a1,
            report_result={"status": "RECORDED", "attempt": self.engine.get_attempt(a1)},
            event_type="SUBMITTED",
        )
        # Exhaust work_codex pool right before QA dispatch!
        self.engine.set_pool_state(pool_id="work_codex", availability="EXHAUSTED", max_slots=1)

        async def _qa_dispatcher(**kwargs):
            return self.engine.dispatch_qa_review(
                actor="scheduler",
                task_id=tid,
                dispatch_id=kwargs["dispatch_id"],
                target_commit_sha=kwargs["commit_sha"],
                model=kwargs["reviewer_model"],
                effort=kwargs["reviewer_effort"],
                lease_seconds=300.0,
            )

        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orchestrator,
            auto_qa_dispatcher=_qa_dispatcher,
            fallback_poll_seconds=2.0,
            enable_toast=False,
        )
        sched.start(reclaim_on_startup=True)
        try:
            settled = await sched.await_tasks([tid], timeout_s=15.0)
            self.assertFalse(settled["timed_out"])
            self.assertEqual(settled["tasks"][tid]["settled_reason"], "PIPELINE_ESCALATED")
            self.assertEqual(settled["tasks"][tid]["escalation"]["code"], "QUOTA_EXHAUSTED")
        finally:
            await sched.stop()

    async def test_sol_review_b1_to_b6_regressions(self) -> None:
        from unittest.mock import patch
        from meowteam.v1.hub_routes import build_scheduler_dispatchers
        from meowteam.v1.scheduler import _STATIC_TOAST_PS_SCRIPT, send_windows_toast_nonblocking

        # B1: Toast uses static PS script + JSON stdin (immune to Unicode smart quotes)
        captured: dict = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["input"] = kwargs.get("input")

        with patch("meowteam.v1.scheduler.sys.platform", "win32"), patch(
            "meowteam.v1.scheduler.subprocess.run", side_effect=_fake_run
        ), patch("meowteam.v1.scheduler.threading.Thread") as mock_thread:
            mock_thread.side_effect = lambda target, **kw: type("T", (), {"start": lambda self: target()})()
            send_windows_toast_nonblocking(title="T’$(calc)", message="M‘;whoami")
        self.assertEqual(captured["cmd"][-1], _STATIC_TOAST_PS_SCRIPT)
        parsed = json.loads(captured["input"])
        self.assertIn("T’$(calc)", parsed["title"])
        self.assertIn("M‘;whoami", parsed["message"])

        # B2: Rename of forbidden file + non-ASCII path caught by --name-status -z
        wt = self.root / "wt-rename"
        _git(self.repo, "worktree", "add", "--detach", str(wt), self.base_sha)
        try:
            _git(wt, "mv", "secrets.txt", "app_moved.py")
            (wt / "中文.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "rename secret and add non-ascii")
            rename_sha = _git(wt, "rev-parse", "HEAD")
        finally:
            _git(self.repo, "worktree", "remove", "--force", str(wt))
        ok, violations, changed = check_commit_scope(
            repo_path=self.repo,
            base_sha=self.base_sha,
            commit_sha=rename_sha,
            in_scope_paths=["app_moved.py"],
            out_of_scope_paths=["secrets.txt"],
        )
        self.assertFalse(ok)
        self.assertIn("secrets.txt", changed)
        self.assertIn("中文.py", changed)

        # B3 + N1: Outbox claim_version fencing prevents stale worker overwriting DONE + idempotent escalation event
        task = self.engine.create_task(actor="leader", objective="Fencing & B6 check", max_auto_reworks=1)
        tid = task["task_id"]
        ob1 = self.engine.enqueue_pipeline_event(
            task_id=tid, attempt_id=None, event_type="PIPELINE_ESCALATED",
            idempotency_key=f"dup-esc-{tid}", payload={"code": "TEST_ESC", "reason": "once"},
        )
        self.engine.enqueue_pipeline_event(
            task_id=tid, attempt_id=None, event_type="PIPELINE_ESCALATED",
            idempotency_key=f"dup-esc-{tid}", payload={"code": "TEST_ESC", "reason": "twice"},
        )
        esc_events = [e for e in self.engine.list_events(task_id=tid) if e["event_type"] == "pipeline.escalated"]
        self.assertEqual(len(esc_events), 1)

        claimed1 = self.engine.claim_pending_outbox(limit=5)
        self.assertEqual(claimed1[0]["claim_version"], 1)
        self.engine.reclaim_stale_processing_outbox(stale_after_seconds=0.0)
        claimed2 = self.engine.claim_pending_outbox(limit=5)
        self.assertEqual(claimed2[0]["claim_version"], 2)
        self.assertIsNotNone(self.engine.mark_outbox_done(ob1["outbox_id"], claim_version=2))
        # Stale worker from claim_version=1 MUST NOT overwrite DONE back to PENDING
        self.assertIsNone(self.engine.mark_outbox_retry(ob1["outbox_id"], error="stale", claim_version=1))
        rows = self.engine.list_pipeline_outbox(task_id=tid)
        self.assertEqual(rows[0]["status"], "DONE")

        # B4: Idempotent reserve_auto_rework on replay for same failed_attempt_id
        d_rw = self.engine.dispatch_attempt(
            actor="leader", task_id=tid, dispatch_id="b4-rw-01",
            model="gpt-6.2-sol", effort="medium", client_entrypoint="codex_cli_exec",
        )
        real_failed_aid = d_rw["attempt"]["attempt_id"]
        self.engine.fail_attempt(
            attempt_id=real_failed_aid, dispatch_id="b4-rw-01", reason="test fail", source="scheduler",
        )
        ok1, c1, _ = self.engine.reserve_auto_rework(tid, real_failed_aid)
        ok2, c2, _ = self.engine.reserve_auto_rework(tid, real_failed_aid)
        ok3, c3, _ = self.engine.reserve_auto_rework(tid, "")
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual((c1, c2), (1, 1))
        self.assertFalse(ok3)
        self.assertEqual(c3, 1)

        # B5: Non-Codex auto_qa_dispatcher escalates WITHOUT occupying any slot
        dummy_state = type("S", (), {"codex_adapter": None})()
        auto_qa_cb, _ = build_scheduler_dispatchers(
            app_state_getter=lambda: dummy_state, engine=self.engine, orchestrator=self.orchestrator,
        )
        non_codex_res = await auto_qa_cb(
            task=task, attempt_id="a1", commit_sha=self.base_sha,
            reviewer_model="gemini-hydrogen", reviewer_effort="medium", dispatch_id="auto-qa-noncodex",
        )
        self.assertTrue(non_codex_res.get("escalated"))
        self.assertEqual(non_codex_res.get("code"), "INTERACTIVE_DISPATCH_REQUIRED")
        self.assertIsNone(self.engine.get_task(tid)["active_attempt_id"])

        # B5: Verifier timeout exit_code=124 escalates immediately as VERIFIER_TIMEOUT
        t_to = self.engine.create_task(actor="leader", objective="Timeout no rework", max_auto_reworks=1)
        self.engine.enqueue_pipeline_event(
            task_id=t_to["task_id"], attempt_id=None, event_type="VERIFY_FAILED",
            idempotency_key=f"vf-124-{t_to['task_id']}",
            payload={"exit_code": 124, "reason": "verifier_exit_124"},
        )
        sched = PipelineScheduler(self.engine, orchestrator=self.orchestrator, enable_toast=False)
        await sched.process_once(limit=10)
        settled_to, reason_to, info_to = sched.inspect_task_settlement(t_to["task_id"])
        self.assertTrue(settled_to)
        self.assertEqual(reason_to, "PIPELINE_ESCALATED")
        self.assertEqual(info_to["escalation"]["code"], "VERIFIER_TIMEOUT")
        self.assertEqual(self.engine.get_task(t_to["task_id"])["auto_rework_count"], 0)

        # B6: inspect_task_settlement checks active_attempt_id (newest) rather than attempts[-1] (oldest)
        t_rec = self.engine.create_task(actor="leader", objective="Active reconciling check")
        d_old = self.engine.dispatch_attempt(
            actor="leader", task_id=t_rec["task_id"], dispatch_id="b6-old-01",
            model="gpt-6.2-sol", effort="medium", client_entrypoint="codex_cli_exec",
        )
        self.engine.fail_attempt(
            attempt_id=d_old["attempt"]["attempt_id"], dispatch_id="b6-old-01", reason="old fail", source="scheduler",
        )
        d_new = self.engine.dispatch_attempt(
            actor="leader", task_id=t_rec["task_id"], dispatch_id="b6-new-02",
            model="gpt-6.2-sol", effort="medium", client_entrypoint="codex_cli_exec",
        )
        self.engine.hold_uncertain_dispatch(
            attempt_id=d_new["attempt"]["attempt_id"], dispatch_id="b6-new-02", source="codex_cli_adapter",
        )
        settled_rec, reason_rec, info_rec = sched.inspect_task_settlement(t_rec["task_id"])
        self.assertTrue(settled_rec)
        self.assertEqual(reason_rec, "RECONCILING")
        self.assertEqual(info_rec["latest_attempt"]["attempt_id"], d_new["attempt"]["attempt_id"])


class TestP02HttpSseAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.state = Path(self._tmp.name) / "state"
        self.token = "owner-p0-2-secret-token-1234567890abcdef"
        self.app = build_hub(
            mounts=(),
            port=8770,
            owner_token=self.token,
            state_dir=self.state,
            require_default_leader=False,
            enable_deepseek_dispatch=False,
            enable_codex_dispatch=False,
        )
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Host": "127.0.0.1:8770",
            "Origin": "http://127.0.0.1:8770",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_outbox_await_sse_and_wait_task_cli(self) -> None:
        with TestClient(self.app, base_url="http://127.0.0.1:8770") as client:
            # 1. Create task with V8 pre-approval fields
            res = client.post(
                "/api/v1/engine/tasks",
                headers=self.headers,
                json={
                    "objective": "P0-2 HTTP smoke",
                    "lane": "L1_STANDARD",
                    "preapproved_reviewer_model": "gpt-6.3-astra",
                    "preapproved_reviewer_effort": "high",
                    "in_scope_paths": ["meowteam/v1"],
                    "out_of_scope_paths": ["README.md"],
                },
            )
            self.assertEqual(res.status_code, 201, res.text)
            task = res.json()
            tid = task["task_id"]
            self.assertEqual(task["preapproved_reviewer_model"], "gpt-6.3-astra")
            self.assertEqual(task["max_auto_reworks"], 1)

            # 2. Outbox endpoint requires auth and returns items
            unauth = client.get("/api/v1/engine/pipeline/outbox", headers={"Host": "127.0.0.1:8770"})
            self.assertEqual(unauth.status_code, 401)

            ob_res = client.get(f"/api/v1/engine/pipeline/outbox?task_id={tid}", headers=self.headers)
            self.assertEqual(ob_res.status_code, 200, ob_res.text)
            self.assertIn("items", ob_res.json())

            # 3. Close task so /pipeline/await resolves immediately
            close_res = client.post(
                f"/api/v1/engine/tasks/{tid}/close",
                headers=self.headers,
                json={"close_reason": "settled for test"},
            )
            self.assertEqual(close_res.status_code, 200, close_res.text)

            await_res = client.get(
                f"/api/v1/engine/pipeline/await?task_ids={tid}&timeout_s=2",
                headers=self.headers,
            )
            self.assertEqual(await_res.status_code, 200, await_res.text)
            data = await_res.json()
            self.assertFalse(data["timed_out"])
            self.assertEqual(data["settled_task_ids"], [tid])
            self.assertEqual(data["tasks"][tid]["settled_reason"], "CLOSED")

            # 4. SSE handshake endpoint returns text/event-stream connected event
            sse_res = client.get(
                f"/api/v1/engine/events/stream?task_id={tid}&once=1",
                headers=self.headers,
            )
            self.assertEqual(sse_res.status_code, 200)
            self.assertIn("text/event-stream", sse_res.headers.get("content-type", ""))
            self.assertIn("event: connected", sse_res.text)

            # 5. wait_task.wait_for_tasks helper works cleanly over mock transport
            def _mock_handler(request: httpx.Request) -> httpx.Response:
                self.assertEqual(request.url.path, "/api/v1/engine/pipeline/await")
                self.assertEqual(request.url.params.get("task_ids"), tid)
                return httpx.Response(200, json=data)

            cli_data = wait_for_tasks(
                task_ids=[tid],
                token=self.token,
                port=8770,
                timeout_s=2.0,
                transport=httpx.MockTransport(_mock_handler),
            )
            self.assertFalse(cli_data["timed_out"])
            self.assertEqual(cli_data["settled_task_ids"], [tid])


class TestP02McpTools(unittest.TestCase):
    def test_mcp_exposes_v1_await_pipeline_tool(self) -> None:
        hub = CockpitHubClient(
            client_app="antigravity",
            default_model="gemini-carbon",
            session_id="test-session",
            token="test-token",
            port=8770,
        )
        mcp = build_v1_mcp(hub)
        tool_names = set(mcp._tool_manager._tools.keys())
        self.assertIn("v1_await_pipeline", tool_names)
        self.assertIn("v1_create_task", tool_names)


if __name__ == "__main__":
    unittest.main()
