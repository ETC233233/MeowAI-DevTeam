"""Fixture tests for local Codex CLI adapter and strict separation from ChatGPT desktop session."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from meowteam.v1.codex_adapter import (
    CodexCliAdapter,
    CodexWakeStore,
    build_codex_handoff_prompt,
    extract_codex_param_evidence,
)
from meowteam.v1.client_capabilities import validate_client_entrypoint
from meowteam.v1.handoff import evaluate_param_verification
from meowteam.v1.engine import EngineError, V1ControlEngine


class CodexAdapterFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = V1ControlEngine(self.root / "v1.sqlite3")
        self.addCleanup(self.engine.close)
        self.store = CodexWakeStore(self.root / "codex_wake.sqlite3")
        self.sessions_dir = self.root / "codex-sessions"
        (self.sessions_dir / "2026" / "12" / "07").mkdir(parents=True)

    def _enable_codex_pool_in_fixture(self) -> None:
        self.engine.set_pool_state(
            pool_id="work_codex",
            availability="AVAILABLE",
            max_slots=1,
            source="fixture_codex_ok",
            ttl_seconds=300,
        )

    def _create_codex_attempt(self, *, effort: str = "medium", dispatch_id: str = "codex-disp-01") -> tuple[dict, dict]:
        task = self.engine.create_task(
            actor="owner",
            objective="Codex CLI fixture low-risk read-only task",
            repo_ref="sample-repo",
            base_sha="base7777",
            acceptance_criteria=["离线核对通过"],
        )
        now_iso = self.engine._now_iso()
        att_id = f"att-{dispatch_id}"
        with self.engine._tx() as conn:
            conn.execute(
                """
                INSERT INTO attempts(
                    attempt_id, task_id, session_id, dispatch_id, request_hash,
                    pool_id, model_id, effort, status, cancel_requested,
                    workspace_path, lease_expires_at, infra_heartbeat_at,
                    client_entrypoint, created_at, updated_at
                ) VALUES (?, ?, NULL, ?, ?, 'work_codex', 'gpt-6.2-sol', ?, 'DISPATCHING', 0, ?, ?, ?, 'codex_cli_exec', ?, ?)
                """,
                (
                    att_id,
                    task["task_id"],
                    dispatch_id,
                    f"hash-{dispatch_id}",
                    effort,
                    str(self.root / "wt-codex"),
                    self.engine._now() + 300,
                    self.engine._now(),
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE tasks SET active_attempt_id=?, updated_at=? WHERE task_id=?",
                (att_id, now_iso, task["task_id"]),
            )
        return task, self.engine.get_attempt(att_id)

    def test_chatgpt_desktop_session_rejected_never_silently_falls_back_to_codex_cli(self) -> None:
        self._enable_codex_pool_in_fixture()
        called = []
        adapter = CodexCliAdapter(
            engine=self.engine,
            state_store=self.store,
            codex_exe=Path(r"C:\Bundled\codex.exe"),
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: called.append(a),
        )
        task, att = self._create_codex_attempt(dispatch_id="codex-sep-01")

        with self.assertRaises(EngineError) as ctx:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="wake current desktop chatgpt session",
                entrypoint="chatgpt_desktop_session",
                model_id="gpt-6.2-sol",
                effort="medium",
            )
        self.assertEqual(ctx.exception.code, "CAPABILITY_UNSUPPORTED")
        self.assertEqual(len(called), 0)

        # Unsupported effort combination (`ultra` on `gpt-6-luna`) rejected without silent downgrade
        with self.assertRaises(EngineError) as ctx_eff:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test unsupported effort",
                entrypoint="codex_cli_exec",
                model_id="gpt-6-luna",
                effort="ultra",
            )
        self.assertEqual(ctx_eff.exception.code, "UNSUPPORTED_EFFORT_FOR_ENTRYPOINT")
        self.assertEqual(len(called), 0)

    def test_quota_gate_blocks_when_work_codex_unknown(self) -> None:
        called = []
        adapter = CodexCliAdapter(
            engine=self.engine,
            state_store=self.store,
            codex_exe=Path(r"C:\Bundled\codex.exe"),
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: called.append(a),
        )
        task, att = self._create_codex_attempt(dispatch_id="codex-gate-01")
        res = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="check gate",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
        )
        self.assertEqual(res["outcome"], "GATE_BLOCKED")
        self.assertFalse(res["dispatched"])
        self.assertEqual(res["gate"]["code"], "QUOTA_UNKNOWN")
        self.assertEqual(len(called), 0)

    def test_override_verification_rejects_arbitrary_expired_cross_task_and_accepts_valid_without_reconsuming(self) -> None:
        called = []

        def fake_runner(cmd, **kwargs):
            called.append(list(cmd))
            tid = f"01999999-aaaa-bbbb-cccc-{len(called):012d}"
            stdout = "\n".join(map(json.dumps, [
                {"type": "thread.started", "thread_id": tid}, {"type": "turn.started"}, {"type": "turn.completed"},
            ]))
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        adapter = CodexCliAdapter(
            engine=self.engine,
            state_store=self.store,
            codex_exe=Path(r"C:\Bundled\codex.exe"),
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )
        # Keep work_codex in UNKNOWN/EXPIRED state by setting an already-expired snapshot
        self.engine.set_pool_state(
            pool_id="work_codex",
            availability="AVAILABLE",
            max_slots=1,
            source="fixture_expired_codex",
            ttl_seconds=1,
        )
        with self.engine._tx() as conn:
            conn.execute("UPDATE pool_states SET expires_at = ? WHERE pool_id = 'work_codex'", (self.engine._now() - 60,))

        task_a, att_a = self._create_codex_attempt(dispatch_id="codex-ov-a-01")
        task_b, att_b = self._create_codex_attempt(dispatch_id="codex-ov-b-01")
        # Release att_b slot initially so att_a can test with 1 slot, then flip later
        self.engine.fail_attempt(attempt_id=att_b["attempt_id"], dispatch_id=att_b["dispatch_id"], reason="free slot", source="fixture")

        # 1. Arbitrary / nonexistent override_id rejected
        r_fake = adapter.trigger_attempt(
            task_id=task_a["task_id"],
            attempt_id=att_a["attempt_id"],
            dispatch_id=att_a["dispatch_id"],
            prompt="fake override",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
            override_id="arbitrary-nonexistent-ov-999",
        )
        self.assertEqual(r_fake["outcome"], "GATE_BLOCKED")
        self.assertFalse(r_fake["dispatched"])
        self.assertEqual(r_fake["gate"]["code"], "OVERRIDE_INVALID")
        self.assertEqual(len(called), 0)

        # 2. Expired override rejected
        ov_exp = self.engine.grant_audit_override(
            actor="owner",
            reason="expired codex override",
            account_ref="fixture-codex",
            pool_id="work_codex",
            task_id=task_a["task_id"],
            target_attempt_id=att_a["attempt_id"],
            ttl_seconds=60,
        )
        with self.engine._tx() as conn:
            conn.execute(
                "UPDATE audit_overrides SET expires_at = ? WHERE override_id = ?",
                (self.engine._now() - 5, ov_exp["override_id"]),
            )
        r_exp = adapter.trigger_attempt(
            task_id=task_a["task_id"],
            attempt_id=att_a["attempt_id"],
            dispatch_id=att_a["dispatch_id"],
            prompt="expired override",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
            override_id=ov_exp["override_id"],
        )
        self.assertEqual(r_exp["outcome"], "GATE_BLOCKED")
        self.assertEqual(r_exp["gate"]["code"], "OVERRIDE_INVALID")
        self.assertEqual(len(called), 0)

        # 3. Cross-task valid override rejected (granted for task_b, passed to task_a)
        ov_cross = self.engine.grant_audit_override(
            actor="owner",
            reason="cross-task override",
            account_ref="fixture-codex",
            pool_id="work_codex",
            task_id=task_b["task_id"],
            target_attempt_id=att_b["attempt_id"],
            ttl_seconds=300,
        )
        r_cross = adapter.trigger_attempt(
            task_id=task_a["task_id"],
            attempt_id=att_a["attempt_id"],
            dispatch_id=att_a["dispatch_id"],
            prompt="cross-task override",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
            override_id=ov_cross["override_id"],
        )
        self.assertEqual(r_cross["outcome"], "GATE_BLOCKED")
        self.assertEqual(r_cross["gate"]["code"], "OVERRIDE_INVALID")
        self.assertEqual(len(called), 0)

        # 4. Valid unconsumed attempt-scoped override succeeds WITHOUT adapter consuming/mutating audit_overrides
        ov_valid_unconsumed = self.engine.grant_audit_override(
            actor="owner",
            reason="valid attempt-scoped override",
            account_ref="fixture-codex",
            pool_id="work_codex",
            task_id=task_a["task_id"],
            target_attempt_id=att_a["attempt_id"],
            ttl_seconds=300,
        )
        r_ok1 = adapter.trigger_attempt(
            task_id=task_a["task_id"],
            attempt_id=att_a["attempt_id"],
            dispatch_id=att_a["dispatch_id"],
            prompt="valid unconsumed override",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
            override_id=ov_valid_unconsumed["override_id"],
        )
        self.assertEqual(r_ok1["outcome"], "COMPLETED")
        self.assertEqual(len(called), 1)
        with self.engine._lock:
            ov_row1 = self.engine._conn.execute(
                "SELECT consumed_at, consumed_attempt_id FROM audit_overrides WHERE override_id=?",
                (ov_valid_unconsumed["override_id"],),
            ).fetchone()
        self.assertIsNone(ov_row1["consumed_at"])

        # 5. Engine-consumed override via resume_handoff succeeds for that exact attempt WITHOUT re-consuming,
        #    and CANNOT be replayed for another attempt!
        ho = self.engine.request_handoff(
            actor="owner",
            task_id=task_a["task_id"],
            from_attempt_id=att_a["attempt_id"],
            trigger_reason="PHASE_COMPLETED",
            next_step="Continue with engine-consumed override",
            requested_model="gpt-6.2-sol",
            requested_effort="high",
            requested_client_entrypoint="codex_cli_exec",
        )
        self.engine.reconcile_handoff_source(
            actor="owner",
            handoff_id=ho["handoff"]["handoff_id"],
            resolution="CANCELLED_SAFE_CHECKPOINT",
            reason="phase 1 done",
            candidate_commit_sha="base7777",
            stop_evidence_event_id=r_ok1["stop_confirmation"]["stop_evidence_event_id"],
        )
        ov_engine_consumed = self.engine.grant_audit_override(
            actor="owner",
            reason="engine-consumed handoff override",
            account_ref="fixture-codex",
            pool_id="work_codex",
            task_id=task_a["task_id"],
            ttl_seconds=300,
        )
        resumed = self.engine.resume_handoff(
            actor="owner",
            handoff_id=ho["handoff"]["handoff_id"],
            dispatch_id="codex-ov-resumed-02",
            confirmed_repo_sha="base7777",
            model="gpt-6.2-sol",
            effort="high",
            client_entrypoint="codex_cli_exec",
            override_id=ov_engine_consumed["override_id"],
            allow_standby_model=True,
        )
        att_a2 = resumed["attempt"]
        with self.engine._lock:
            ov_before = self.engine._conn.execute(
                "SELECT consumed_at, consumed_attempt_id FROM audit_overrides WHERE override_id=?",
                (ov_engine_consumed["override_id"],),
            ).fetchone()
        self.assertIsNotNone(ov_before["consumed_at"])
        self.assertEqual(ov_before["consumed_attempt_id"], att_a2["attempt_id"])

        r_ok2 = adapter.trigger_attempt(
            task_id=task_a["task_id"],
            attempt_id=att_a2["attempt_id"],
            dispatch_id=att_a2["dispatch_id"],
            prompt="valid engine-consumed override",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="high",
            override_id=ov_engine_consumed["override_id"],
        )
        self.assertEqual(r_ok2["outcome"], "COMPLETED")
        self.assertEqual(len(called), 2)
        with self.engine._lock:
            ov_after = self.engine._conn.execute(
                "SELECT consumed_at, consumed_attempt_id FROM audit_overrides WHERE override_id=?",
                (ov_engine_consumed["override_id"],),
            ).fetchone()
        self.assertEqual(ov_after["consumed_at"], ov_before["consumed_at"])
        self.assertEqual(ov_after["consumed_attempt_id"], att_a2["attempt_id"])

        # Replaying that engine-consumed override on a different launchable attempt is rejected
        self.engine.fail_attempt(attempt_id=att_a2["attempt_id"], dispatch_id=att_a2["dispatch_id"], reason="free slot", source="fixture")
        task_c, att_c = self._create_codex_attempt(dispatch_id="codex-ov-replay-03")
        with self.engine._tx() as conn:
            conn.execute("UPDATE attempts SET task_id=? WHERE attempt_id=?", (task_a["task_id"], att_c["attempt_id"]))
        replay_gate = adapter.check_quota_gate(
            task_id=task_a["task_id"],
            attempt_id=att_c["attempt_id"],
            dispatch_id=att_c["dispatch_id"],
            allow_v1_override_id=ov_engine_consumed["override_id"],
        )
        self.assertFalse(replay_gate["allowed"])
        self.assertEqual(replay_gate["code"], "OVERRIDE_INVALID")

    def test_exec_receipt_must_bind_one_completed_turn_to_the_requested_thread(self):
        self._enable_codex_pool_in_fixture()
        tid = "thread-receipt-123"
        other = "thread-receipt-234"
        started = {"type": "thread.started", "thread_id": tid}
        turn = {"type": "turn.started"}
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "fixture"}}
        done = {"type": "turn.completed"}
        failed = {"type": "turn.failed", "error": {"message": "fixture"}}
        for i, (name, events, resume_id, rc, success) in enumerate([
            ("empty-resume", [], tid, 0, False),
            ("incomplete", [started, turn, message], "", 0, False),
            ("failed", [started, turn, message, failed], "", 0, False),
            ("mismatched-resume", [started, turn, message, done], other, 0, False),
            ("ambiguous-session", [started, {"type": "thread.started", "thread_id": other}, turn, done], "", 0, False),
            ("missing-start", [started, done], "", 0, False),
            ("truncated-json", [started, turn, "truncated", done], "", 0, False),
            ("nonzero-exit", [started, turn, message, done], tid, 1, False),
            ("good-resume", [started, turn, message, done], tid, 0, True),
        ]):
            with self.subTest(name=name):
                task, att = self._create_codex_attempt(dispatch_id=f"receipt-{i}")
                stdout = "\n".join(json.dumps(event) if isinstance(event, dict) else "{" for event in events)
                adapter = CodexCliAdapter(
                    engine=self.engine, state_store=self.store, codex_exe=Path("fixture-codex"),
                    sessions_dir=self.sessions_dir,
                    runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=""),
                )
                result = adapter.trigger_attempt(task_id=task["task_id"], attempt_id=att["attempt_id"],
                    dispatch_id=att["dispatch_id"], prompt="fixture", resume_thread_id=resume_id)
                self.engine.fail_attempt(attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                                         reason="release fixture slot", source="fixture")
                self.assertEqual(result["outcome"], "COMPLETED" if success else "UNCERTAIN")
                self.assertEqual(result["launch"]["state"], "completed" if success else "uncertain")
                self.assertEqual(result["final_message"], "fixture" if success else "")
                self.assertEqual(bool(result["stop_confirmation"]), rc == 0)
                if name in ("empty-resume", "mismatched-resume", "ambiguous-session"):
                    self.assertEqual(result["thread_id"], "")
                    self.assertFalse(result["param_evidence"]["evidence_found"])

    def test_only_terminal_or_legacy_agent_messages_become_final_report(self):
        import sys
        self._enable_codex_pool_in_fixture()
        for i, (messages, expected) in enumerate([
            ([("commentary", "running"), ("partial_answer", "not finished")], ""),
            ([("commentary", "working"), ("final_answer", "real report"), ("commentary", "progress")], "real report"),
            ([(None, "legacy report")], "legacy report"),
        ]):
            with self.subTest(messages=messages):
                task, att = self._create_codex_attempt(dispatch_id=f"phase-events-{i}")
                events = [{"type": "thread.started", "thread_id": f"phase-example-{i}"}, {"type": "turn.started"}]
                for j, (phase, content) in enumerate(messages):
                    item = {"id": f"item_{j}", "type": "agent_message", "text": content}
                    if phase is not None:
                        item["phase"] = phase
                    events.append({"type": "item.completed", "item": item})
                events.append({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1,
                                "cached_input_tokens": 0, "reasoning_output_tokens": 0}})
                stdout = "\n".join(map(json.dumps, events))
                def runner(cmd, **kwargs):
                    # A subprocess emits the official stdout JSONL event format;
                    # no vendor executable, account, API key or network is used.
                    return subprocess.run([sys.executable, "-c", f"print({stdout!r})"], **kwargs)
                adapter = CodexCliAdapter(
                    engine=self.engine, state_store=self.store, codex_exe=Path("fixture-codex"),
                    sessions_dir=self.sessions_dir, runner=runner,
                )
                receipt = adapter.trigger_attempt(task_id=task["task_id"], attempt_id=att["attempt_id"],
                    dispatch_id=att["dispatch_id"], prompt="fixture", workspace_path=str(self.root))
                self.engine.fail_attempt(attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                                         reason="release fixture slot", source="fixture")
                self.assertEqual(receipt["outcome"], "COMPLETED")
                self.assertEqual(receipt["final_message"], expected)

    def test_resume_keeps_workspace_sandbox_and_requires_new_parameter_evidence(self):
        self._enable_codex_pool_in_fixture()
        tid = "resume-receipt-123"
        rollout = self.sessions_dir / f"rollout-{tid}.jsonl"
        context = json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "medium"}}) + "\n"
        rollout.write_text(context, encoding="utf-8")
        for i, fresh in enumerate((False, True)):
            with self.subTest(fresh=fresh):
                task, att = self._create_codex_attempt(dispatch_id=f"resume-params-{i}")
                def runner(cmd, **kwargs):
                    prefix = cmd[cmd.index("exec") + 1:cmd.index("resume")]
                    self.assertEqual(prefix, ["--sandbox", "read-only", "-C", str(self.root)])
                    self.assertEqual(cmd[-3:], ["--", tid, "fixture"])
                    if fresh:
                        with rollout.open("a", encoding="utf-8") as out:
                            out.write(context)
                    stdout = "\n".join(map(json.dumps, [
                        {"type": "thread.started", "thread_id": tid}, {"type": "turn.started"}, {"type": "turn.completed"},
                    ]))
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
                adapter = CodexCliAdapter(engine=self.engine, state_store=self.store, codex_exe=Path("fixture-codex"),
                                          sessions_dir=self.sessions_dir, runner=runner)
                result = adapter.trigger_attempt(task_id=task["task_id"], attempt_id=att["attempt_id"],
                    dispatch_id=att["dispatch_id"], prompt="fixture", workspace_path=str(self.root), resume_thread_id=tid)
                self.assertEqual(result["outcome"], "COMPLETED")
                self.assertEqual(result["param_verification"]["status"], "MATCHED" if fresh else "UNKNOWN")
                self.engine.fail_attempt(attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                                         reason="release fixture slot", source="fixture")

    def test_green_quota_rejects_invalid_and_non_launchable_attempts_without_spawning(self) -> None:
        self._enable_codex_pool_in_fixture()
        called = []
        adapter = CodexCliAdapter(
            engine=self.engine,
            state_store=self.store,
            codex_exe=Path(r"C:\Bundled\codex.exe"),
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: called.append(a),
        )
        task, att = self._create_codex_attempt(dispatch_id="codex-state-guard-01")

        # 1. Empty, whitespace-only, nonexistent attempt / wrong task_id / wrong dispatch_id under AVAILABLE green quota
        for tid_arg, aid_arg, did_arg in (
            (task["task_id"], "", "codex-state-guard-01"),
            (task["task_id"], "   ", "codex-state-guard-01"),
            ("", att["attempt_id"], att["dispatch_id"]),
            (task["task_id"], att["attempt_id"], "  "),
            (task["task_id"], "att-does-not-exist", "codex-state-guard-01"),
            ("wrong-task-id", att["attempt_id"], att["dispatch_id"]),
            (task["task_id"], att["attempt_id"], "wrong-dispatch-id"),
        ):
            r = adapter.trigger_attempt(
                task_id=tid_arg,
                attempt_id=aid_arg,
                dispatch_id=did_arg,
                prompt="should not launch",
                entrypoint="codex_cli_exec",
                model_id="gpt-6.2-sol",
                effort="medium",
            )
            self.assertEqual(r["outcome"], "GATE_BLOCKED")
            self.assertEqual(r["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
            self.assertFalse(r["dispatched"])

        # 2. Wrong pool (gemini) rejected under green quota
        with self.engine._tx() as conn:
            conn.execute("UPDATE attempts SET pool_id='gemini' WHERE attempt_id=?", (att["attempt_id"],))
        r_pool = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="wrong pool",
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
        )
        self.assertEqual(r_pool["outcome"], "GATE_BLOCKED")
        self.assertEqual(r_pool["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
        with self.engine._tx() as conn:
            conn.execute("UPDATE attempts SET pool_id='work_codex' WHERE attempt_id=?", (att["attempt_id"],))

        # 3. Non-launchable states (RECONCILING, SUBMITTED, FAILED, CANCELLED, VERIFIED) rejected under green quota
        for bad_status in ("RECONCILING", "SUBMITTED", "FAILED", "CANCELLED", "VERIFIED"):
            with self.engine._tx() as conn:
                conn.execute("UPDATE attempts SET status=? WHERE attempt_id=?", (bad_status, att["attempt_id"]))
            r_st = adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt=f"status {bad_status}",
                entrypoint="codex_cli_exec",
                model_id="gpt-6.2-sol",
                effort="medium",
            )
            self.assertEqual(r_st["outcome"], "GATE_BLOCKED")
            self.assertEqual(r_st["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
            self.assertFalse(r_st["dispatched"])

        self.assertEqual(len(called), 0)

    def test_codex_cli_trigger_param_audit_dedup_and_handoff_effort_switch(self) -> None:
        self._run_handoff("gpt-6.2-sol")

    def test_sol_to_astra_handoff(self):
        self._run_handoff("gpt-6.3-astra")

    def test_expired_lease_after_local_reservation_prevents_launch(self):
        self._enable_codex_pool_in_fixture()
        task, att = self._create_codex_attempt()
        adapter = CodexCliAdapter(engine=self.engine, state_store=self.store, codex_exe=Path("codex.exe"),
                                  sessions_dir=self.sessions_dir, runner=lambda *a, **kw: self.fail("unexpected launch"))
        reserve = self.store.reserve
        def expire(**kwargs):
            result = reserve(**kwargs)
            with self.engine._tx() as conn:
                conn.execute("UPDATE attempts SET lease_expires_at=0 WHERE attempt_id=?", (att["attempt_id"],))
            return result
        with patch.object(self.store, "reserve", side_effect=expire):
            result = adapter.trigger_attempt(task_id=task["task_id"], attempt_id=att["attempt_id"],
                                             dispatch_id=att["dispatch_id"], prompt="fixture")
        self.assertEqual(result["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
        self.assertFalse(result["dispatched"])

    def test_invalid_fallback_graph_is_rejected(self):
        from meowteam.v1.profiles import DEFAULT_PROFILES_PATH, load_model_profiles
        path = self.root / "profiles.json"
        for case in ("duplicate", "unknown", "cycle"):
            raw = json.loads(DEFAULT_PROFILES_PATH.read_text(encoding="utf-8"))
            models = raw["models"]
            if case == "duplicate":
                models.append(models[0])
            else:
                astra = next(m for m in models if m["model_id"] == "gpt-6.3-astra")
                astra["escalation"] = {"fallback_model_id": "missing" if case == "unknown" else "gpt-6.2-sol"}
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.subTest(case=case), self.assertRaises(ValueError):
                load_model_profiles(path)

    def test_astra_identity_and_client_contract(self):
        registry = self.engine.profiles
        target = registry.get("astra")
        self.assertEqual(target.model_id, "gpt-6.3-astra")
        self.assertEqual(target.display_name, "GPT-6.3 Astra")
        self.assertEqual(registry.get("sol").escalation["fallback_model_id"], target.model_id)
        old = "gpt-6.2-astra"
        self.assertIsNone(registry.get(old))
        for ep in ("chatgpt_desktop_session", "codex_cli_exec"):
            validate_client_entrypoint(ep, model_id=target.model_id)
            with self.assertRaisesRegex(ValueError, "UNSUPPORTED_MODEL"):
                validate_client_entrypoint(ep, model_id=old)
        for effort in target.supported_efforts:
            validate_client_entrypoint("codex_cli_exec", model_id=target.model_id, effort=effort)
        for observed, status in [(old, "MISMATCH"), (target.model_id+"-high", "MATCHED"), (None, "UNKNOWN")]:
            audit = evaluate_param_verification(requested_model=target.model_id, requested_effort="high",
                                                observed_model=observed, observed_effort="high")
            self.assertEqual(audit["status"], status)

    def test_cannot_swap_model_or_effort_on_existing_attempt(self):
        self._enable_codex_pool_in_fixture()
        task, att = self._create_codex_attempt()
        adapter = CodexCliAdapter(engine=self.engine, state_store=self.store, codex_exe=Path("codex.exe"),
                                  sessions_dir=self.sessions_dir, runner=lambda *a, **kw: self.fail("unexpected launch"))
        for model, effort in (("gpt-6.3-astra", "medium"), ("gpt-6.2-sol", "high")):
            res = adapter.trigger_attempt(task_id=task["task_id"], attempt_id=att["attempt_id"],
                                          dispatch_id=att["dispatch_id"], prompt="test", model_id=model, effort=effort)
            self.assertEqual(res["gate"]["code"], "ATTEMPT_PARAMETER_MISMATCH")
        self._create_codex_attempt(dispatch_id="another-launch")
        self.engine.set_pool_state(pool_id="work_codex", availability="LOW", max_slots=4)
        gate = adapter.check_quota_gate(task_id=task["task_id"], attempt_id=att["attempt_id"],
                                        dispatch_id=att["dispatch_id"])
        self.assertEqual(gate["code"], "SLOT_OCCUPIED")

    def _run_handoff(self, target_model):
        self._enable_codex_pool_in_fixture()
        run_cmds: list[list[str]] = []
        creds_during_spawn: list[int] = []

        def fake_runner(cmd, **kwargs):
            run_cmds.append(list(cmd))
            # Verify NO runner stop credential has been issued yet or passed into child codex.exe cmd/env!
            with self.engine._lock:
                cred_count = self.engine._conn.execute("SELECT COUNT(*) FROM runner_stop_credentials").fetchone()[0]
            creds_during_spawn.append(int(cred_count))
            self.assertNotIn("meow_adapter_", " ".join(str(x) for x in cmd))
            self.assertNotIn("meow_adapter_", json.dumps(kwargs.get("env") or {}))
            self.assertNotIn("X-Meow-Adapter-Token", json.dumps(kwargs.get("env") or {}))
            m_idx = cmd.index("-m") + 1
            model_arg = cmd[m_idx]
            eff_arg = next(
                c.split("=", 1)[1].strip('"')
                for c in cmd
                if isinstance(c, str) and c.startswith("model_reasoning_effort=")
            )
            tid = f"01999999-aaaa-bbbb-cccc-{len(run_cmds):012d}"
            rollout = self.sessions_dir / "2026" / "12" / "07" / f"rollout-2026-12-07T12-00-00-{tid}.jsonl"
            rollout.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "turn_context", "payload": {"model": model_arg, "effort": eff_arg, "summary": "none"}}),
                        json.dumps({"type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "ENCRYPTED_NEVER_EXTRACTED"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            stdout = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": tid}),
                    json.dumps({"type": "turn.started"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"OK {model_arg}/{eff_arg}"}}),
                    json.dumps({"type": "turn.completed"}),
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        adapter = CodexCliAdapter(
            engine=self.engine,
            state_store=self.store,
            codex_exe=Path(r"C:\Bundled\codex.exe"),
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )

        # 1. Trigger Attempt 1 at gpt-6.2-sol / medium
        task, att1 = self._create_codex_attempt(effort="medium", dispatch_id="codex-run-01")
        r1 = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            prompt="Phase 1 read-only check",
            workspace_path=str(self.root),
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
        )
        self.assertEqual(r1["outcome"], "COMPLETED")
        self.assertEqual(r1["thread_id"], "01999999-aaaa-bbbb-cccc-000000000001")
        self.assertEqual(r1["param_verification"]["status"], "MATCHED")
        self.assertEqual(r1["param_evidence"]["observed_model"], "gpt-6.2-sol")
        self.assertEqual(r1["param_evidence"]["observed_effort"], "medium")
        self.assertNotIn("ENCRYPTED_NEVER_EXTRACTED", json.dumps(r1))
        # Runner stop credential is NOT issued before child exit and NEVER enters child cmd/env or return payload
        self.assertEqual(creds_during_spawn[0], 0)
        self.assertNotIn("meow_adapter_", json.dumps(r1))
        self.assertEqual(r1["stop_confirmation"]["verified_by"], "codex_cli_adapter")
        self.assertTrue(r1["stop_confirmation"]["credential_id"].startswith("rsc-"))

        # 2. Duplicate trigger suppressed
        dup = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            prompt="Phase 1 read-only check",
            workspace_path=str(self.root),
            entrypoint="codex_cli_exec",
            model_id="gpt-6.2-sol",
            effort="medium",
        )
        self.assertEqual(dup["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertEqual(len(run_cmds), 1)

        # 3. Handoff to brand-new session switching medium -> high after safe reconcile
        ho_req = self.engine.request_handoff(
            actor="owner",
            task_id=task["task_id"],
            from_attempt_id=att1["attempt_id"],
            trigger_reason="MODEL_OR_EFFORT_SWITCH",
            trigger_detail="交接至全新 Codex 会话并切换 medium -> high",
            verified_progress=["阶段 1 已确认仓库状态"],
            evidence_refs=[r1["param_evidence"]["evidence_ref"]],
            todos=["以 high 档位确认并提交报告"],
            next_step="确认仓库 SHA base7777 后完成最终报告",
            requested_model=target_model,
            requested_effort="high",
            requested_client_entrypoint="codex_cli_exec",
        )
        self.assertEqual(ho_req["handoff"]["status"], "PENDING_RECONCILE")
        self.assertIsNotNone(r1["stop_confirmation"])
        self.assertTrue(r1["stop_confirmation"]["confirmed"])
        self.engine.reconcile_handoff_source(
            actor="owner",
            handoff_id=ho_req["handoff"]["handoff_id"],
            resolution="CANCELLED_SAFE_CHECKPOINT",
            reason="phase 1 reconciled",
            candidate_commit_sha="base7777",
            stop_evidence_event_id=r1["stop_confirmation"]["stop_evidence_event_id"],
        )
        resumed = self.engine.resume_handoff(
            actor="owner",
            handoff_id=ho_req["handoff"]["handoff_id"],
            dispatch_id="codex-handoff-01",
            confirmed_repo_sha="base7777",
            model=target_model,
            effort="high",
            client_entrypoint="codex_cli_exec",
            to_external_session_ref="01999999-aaaa-bbbb-cccc-000000000002",
            allow_standby_model=True,
        )
        att2 = resumed["attempt"]
        r2 = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            prompt=build_codex_handoff_prompt(resumed["handoff"]),
            workspace_path=str(self.root),
            entrypoint="codex_cli_exec",
            model_id=target_model,
            effort="high",
        )
        self.assertEqual(r2["outcome"], "COMPLETED")
        self.assertEqual(r2["thread_id"], "01999999-aaaa-bbbb-cccc-000000000002")
        self.assertNotEqual(r2["thread_id"], r1["thread_id"])
        self.assertEqual(r2["param_verification"]["status"], "MATCHED")
        self.assertEqual(r2["param_evidence"]["observed_effort"], "high")
        self.assertEqual(r2["param_evidence"]["observed_model"], target_model)
        self.assertEqual(run_cmds[-1][run_cmds[-1].index("-m")+1], target_model)


if __name__ == "__main__":
    unittest.main()
