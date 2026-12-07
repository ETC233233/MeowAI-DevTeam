"""Fixture tests for local Codex CLI adapter and strict separation from ChatGPT desktop session."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from meowteam.v1.codex_adapter import (
    CodexCliAdapter,
    CodexWakeStore,
    build_codex_handoff_prompt,
    extract_codex_param_evidence,
)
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

    def test_codex_cli_trigger_param_audit_dedup_and_handoff_effort_switch(self) -> None:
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
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"OK {model_arg}/{eff_arg}"}}),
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
            requested_model="gpt-6.2-sol",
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
            model="gpt-6.2-sol",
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
            model_id="gpt-6.2-sol",
            effort="high",
        )
        self.assertEqual(r2["outcome"], "COMPLETED")
        self.assertEqual(r2["thread_id"], "01999999-aaaa-bbbb-cccc-000000000002")
        self.assertNotEqual(r2["thread_id"], r1["thread_id"])
        self.assertEqual(r2["param_verification"]["status"], "MATCHED")
        self.assertEqual(r2["param_evidence"]["observed_effort"], "high")


if __name__ == "__main__":
    unittest.main()
