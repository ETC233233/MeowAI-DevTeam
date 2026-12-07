"""Fixture tests for DeepSeek Harness thin adapter, wake probe, cash-pool gate, and handoff."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from meowteam.budget import BudgetGate
from meowteam.v1.cockpit import zstd_decompression_available
from meowteam.v1.deepseek_adapter import (
    DeepSeekHarnessAdapter,
    DeepSeekWakeStore,
    build_dsh_model_patch_yaml,
    build_handoff_recovery_prompt,
    extract_deepseek_param_evidence,
)
from meowteam.v1.engine import EngineError, V1ControlEngine


def _compress_zstd_events(*events: dict) -> bytes:
    payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8")
    try:
        import compression.zstd as _czstd

        return _czstd.compress(payload)
    except ImportError:
        import zstandard as _zstandard

        return _zstandard.ZstdCompressor().compress(payload)


class DeepSeekAdapterFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = V1ControlEngine(self.root / "v1.sqlite3")
        self.addCleanup(self.engine.close)
        self.store = DeepSeekWakeStore(self.root / "dsh_wake.sqlite3")
        self.sessions_dir = self.root / "dsh-sessions"
        (self.sessions_dir / "ws-test").mkdir(parents=True)

    def _enable_deepseek_pool_in_fixture(self) -> None:
        self.engine.set_pool_state(
            pool_id="deepseek",
            availability="AVAILABLE",
            max_slots=1,
            source="fixture_balance_ok",
            ttl_seconds=300,
        )

    def _create_open_attempt(self, *, effort: str = "low", dispatch_id: str = "dsh-disp-01") -> tuple[dict, dict]:
        task = self.engine.create_task(
            actor="owner",
            objective="DSH fixture low-risk offline task",
            repo_ref="sample-repo",
            base_sha="base1111",
            acceptance_criteria=["离线测试通过"],
        )
        # Insert a valid deepseek attempt row directly via engine transaction (fixture only, keeping Stage-1 profiles frozen)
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
                ) VALUES (?, ?, NULL, ?, ?, 'deepseek', 'deepseek-v4.1-flash-1017', ?, 'DISPATCHING', 0, ?, ?, ?, 'deepseek_harness_headless', ?, ?)
                """,
                (
                    att_id,
                    task["task_id"],
                    dispatch_id,
                    f"hash-{dispatch_id}",
                    effort,
                    str(self.root / "wt-dsh"),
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

    def test_cash_pool_gate_blocks_when_balance_unknown_never_bypasses(self) -> None:
        gate = BudgetGate(self.root / "budget.sqlite3", self.root / "quota-observations.json")
        self.addCleanup(gate.close)
        called = []

        def fake_runner(*args, **kwargs):
            called.append(args)
            return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )
        task, att = self._create_open_attempt(dispatch_id="dsh-gate-block-01")
        res = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="run offline check",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(res["outcome"], "GATE_BLOCKED")
        self.assertFalse(res["dispatched"])
        self.assertEqual(res["gate"]["code"], "QUOTA_UNKNOWN")
        self.assertEqual(len(called), 0)

    def test_unsupported_entrypoint_and_effort_combinations_rejected_without_silent_downgrade(self) -> None:
        self._enable_deepseek_pool_in_fixture()
        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
        )
        task, att = self._create_open_attempt(dispatch_id="dsh-unsup-01")

        # 1. Webhook does NOT support explicit reasoning effort -> rejected (never silently dropped!)
        with self.assertRaises(EngineError) as ctx_eff:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_webhook",
                model_id="deepseek-v4.1-flash-1017",
                effort="high",
            )
        self.assertEqual(ctx_eff.exception.code, "CAPABILITY_UNSUPPORTED")

        # 2. Webhook does NOT support resuming existing session -> rejected
        with self.assertRaises(EngineError) as ctx_res:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_webhook",
                model_id="deepseek-v4.1-flash-1017",
                effort=None,
                resume_session_id="session-old-1",
            )
        self.assertEqual(ctx_res.exception.code, "CAPABILITY_UNSUPPORTED")

        # 3. Headless rejects unsupported effort `ultra` on deepseek-v4.1-flash-1017
        with self.assertRaises(EngineError) as ctx_ultra:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_headless",
                model_id="deepseek-v4.1-flash-1017",
                effort="ultra",
            )
        self.assertEqual(ctx_ultra.exception.code, "UNSUPPORTED_EFFORT_FOR_ENTRYPOINT")

    @unittest.skipUnless(zstd_decompression_available(), "requires zstd decompression support")
    def test_trigger_dedup_crash_reconcile_param_evidence_and_effort_switch_handoff(self) -> None:
        self._enable_deepseek_pool_in_fixture()
        run_cmds: list[list[str]] = []
        observed_child_envs: list[dict] = []
        creds_during_spawn: list[int] = []

        def fake_runner(cmd, **kwargs):
            run_cmds.append(list(cmd))
            observed_child_envs.append(dict(kwargs.get("env") or {}))
            # Verify NO runner stop credential has been issued yet or passed into child cmd/env/patch!
            with self.engine._lock:
                cred_count = self.engine._conn.execute("SELECT COUNT(*) FROM runner_stop_credentials").fetchone()[0]
            creds_during_spawn.append(int(cred_count))
            # Inspect the generated --patch overlay YAML before returning
            patch_idx = cmd.index("--patch") + 1
            patch_raw = Path(cmd[patch_idx]).read_text(encoding="utf-8")
            self.assertNotIn("meow_adapter_", " ".join(str(x) for x in cmd))
            self.assertNotIn("meow_adapter_", patch_raw)
            self.assertNotIn("meow_adapter_", json.dumps(kwargs.get("env") or {}))
            patch_data = json.loads(patch_raw)
            eff = patch_data[0]["config"]["reasoningEffort"]
            sid = f"session-dsh-fix-{len(run_cmds)}"
            sess_file = self.sessions_dir / "ws-test" / sid / "session.v4.jsonl.zstd"
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            sess_file.write_bytes(
                _compress_zstd_events(
                    {
                        "type": "model/selection",
                        "seq": 10,
                        "time": 1796600000000,
                        "data": {"provider": "deepseek-account", "model": "deepseek-flash", "reasoningEffort": eff},
                    },
                    {
                        "type": "assistant/message",
                        "seq": 11,
                        "time": 1796600001000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "reasoning", "text": "PRIVATE_DSH_THOUGHT_NEVER_EXTRACTED"},
                                    {"type": "text", "text": "done"},
                                ],
                            }
                        },
                    },
                )
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"sessionId": sid}) + "\n", stderr="")

        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )

        # 1. Trigger Attempt 1 at effort=low -> succeeds, extracts real zstd model/selection, zero raw reasoning!
        task, att1 = self._create_open_attempt(effort="low", dispatch_id="dsh-run-01")
        r1 = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            prompt="Phase 1 work",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(r1["outcome"], "COMPLETED")
        self.assertEqual(r1["external_session_id"], "session-dsh-fix-1")
        self.assertEqual(r1["param_verification"]["status"], "MATCHED")
        self.assertEqual(r1["param_evidence"]["observed_model"], "deepseek-flash")
        self.assertEqual(r1["param_evidence"]["observed_effort"], "low")
        self.assertNotIn("PRIVATE_DSH_THOUGHT_NEVER_EXTRACTED", json.dumps(r1))
        # Runner stop credential is NOT issued before child exit and NEVER enters child cmd/env/patch or return payload
        self.assertEqual(creds_during_spawn[0], 0)
        self.assertNotIn("meow_adapter_", json.dumps(r1))
        self.assertEqual(r1["stop_confirmation"]["verified_by"], "deepseek_harness_adapter")
        self.assertTrue(r1["stop_confirmation"]["credential_id"].startswith("rsc-"))

        # 2. Duplicate trigger for same (task_id, attempt_id) is suppressed (persistent at-most-once guard!)
        dup = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            prompt="Phase 1 work",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(dup["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertFalse(dup["dispatched"])
        self.assertEqual(len(run_cmds), 1)

        # 3. Crash/restart mid-execution simulation -> reconcile_after_restart holds RECONCILING & NEVER relaunches!
        task2, att2 = self._create_open_attempt(effort="low", dispatch_id="dsh-crash-01")
        self.store.reserve(
            task_id=task2["task_id"],
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            entrypoint="deepseek_harness_headless",
            requested_model="deepseek-v4.1-flash-1017",
            requested_effort="low",
        )
        rec_list = adapter.reconcile_after_restart()
        self.assertEqual(len(rec_list), 1)
        self.assertFalse(rec_list[0]["relaunched"])
        self.assertEqual(rec_list[0]["attempt_status"], "RECONCILING")
        self.assertEqual(self.engine.get_attempt(att2["attempt_id"])["status"], "RECONCILING")
        # Release task2's reconciled attempt so task1 can acquire the single deepseek slot for handoff
        self.engine.fail_attempt(
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            reason="crash fixture reconciled & closed",
            source="fixture",
        )

        # 4. Handoff Attempt 1 (low -> medium) into a brand-new session after reconciling Attempt 1
        ho_req = self.engine.request_handoff(
            actor="owner",
            task_id=task["task_id"],
            from_attempt_id=att1["attempt_id"],
            trigger_reason="MODEL_OR_EFFORT_SWITCH",
            trigger_detail="切换档位 low -> medium 并交接至新会话",
            verified_progress=["阶段 1 已完成并通过夹具检查"],
            evidence_refs=[r1["param_evidence"]["evidence_ref"]],
            todos=["以 medium 档位复核并回报"],
            next_step="确认仓库 SHA base1111 后完成阶段 2",
            requested_model="deepseek-v4.1-flash-1017",
            requested_effort="medium",
            requested_client_entrypoint="deepseek_harness_headless",
        )
        self.assertEqual(ho_req["handoff"]["status"], "PENDING_RECONCILE")
        self.assertIsNotNone(r1["stop_confirmation"])
        self.assertTrue(r1["stop_confirmation"]["confirmed"])
        self.engine.reconcile_handoff_source(
            actor="owner",
            handoff_id=ho_req["handoff"]["handoff_id"],
            resolution="CANCELLED_SAFE_CHECKPOINT",
            reason="phase 1 checkpoint confirmed",
            candidate_commit_sha="base1111",
            stop_evidence_event_id=r1["stop_confirmation"]["stop_evidence_event_id"],
        )
        resumed = self.engine.resume_handoff(
            actor="owner",
            handoff_id=ho_req["handoff"]["handoff_id"],
            dispatch_id="dsh-handoff-resume-01",
            confirmed_repo_sha="base1111",
            model="deepseek-v4.1-flash-1017",
            effort="medium",
            client_entrypoint="deepseek_harness_headless",
            to_external_session_ref="session-dsh-fix-2",
            allow_standby_model=True,
        )
        att_new = resumed["attempt"]
        recovery_prompt = build_handoff_recovery_prompt(resumed["handoff"])
        self.assertIn("base1111", recovery_prompt)
        r2 = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att_new["attempt_id"],
            dispatch_id=att_new["dispatch_id"],
            prompt=recovery_prompt,
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="medium",
        )
        self.assertEqual(r2["outcome"], "COMPLETED")
        self.assertEqual(r2["external_session_id"], "session-dsh-fix-2")
        self.assertEqual(r2["param_verification"]["status"], "MATCHED")
        self.assertEqual(r2["param_evidence"]["observed_effort"], "medium")

    def test_wake_readiness_probe_mjs_parses_structured_trigger_and_rejects_effort(self) -> None:
        probe = Path(__file__).resolve().parents[1] / "integrations" / "deepseek" / "wake-readiness-probe.mjs"
        script = (
            f"import {{ parseTriggerPayload }} from {json.dumps(probe.as_uri())};\n"
            "const a = parseTriggerPayload('0123456789abcdef0123456789abcdef');\n"
            "const b = parseTriggerPayload(JSON.stringify({task_id:'0123456789abcdef0123456789abcdef', attempt_id:'att-1', effort:'high'}));\n"
            "const c = parseTriggerPayload(JSON.stringify({task_id:'0123456789abcdef0123456789abcdef', attempt_id:'att-2', provider:'deepseek-account', model:'deepseek-flash'}));\n"
            "console.log(JSON.stringify({a, b, c}));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["a"]["taskId"], "0123456789abcdef0123456789abcdef")
        self.assertTrue(out["b"]["rejected"])
        self.assertEqual(out["b"]["code"], "CAPABILITY_UNSUPPORTED")
        self.assertEqual(out["c"]["dedupKey"], "0123456789abcdef0123456789abcdef:att-2")
        self.assertEqual(out["c"]["model"], "deepseek-flash")


if __name__ == "__main__":
    unittest.main()
