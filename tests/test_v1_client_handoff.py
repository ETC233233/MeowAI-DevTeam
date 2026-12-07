"""Fixture tests for the shared client handoff contract, capability matrix, and parameter audit."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.client_capabilities import validate_client_entrypoint
from meowteam.v1.engine import V1ControlEngine
from meowteam.v1.handoff import assert_no_private_thought_fields
from meowteam.v1.migrations import CURRENT_SCHEMA_VERSION, MIGRATIONS

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "v1-handoff-owner-token-" + "b" * 24


class ClientHandoffContractFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        self.neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
        cm = TestClient(self.neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        async def disp(req: httpx.Request):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.neon), base_url="http://127.0.0.1:8766"
            ) as c:
                return await c.request(
                    req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content
                )

        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": self.neon.state.tokens["leader"]},
            state_dir=self.root / "hub",
            bootstrap_dir=self.root / "boot",
            require_default_leader=False,
            owner_token=OWNER_TOKEN,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _owner_headers(self, idem: str | None = None) -> dict[str, str]:
        h = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        if idem:
            h["Idempotency-Key"] = idem
        return h

    def _grant_override(self, task_id: str, pool_id: str = "gemini") -> str:
        res = self.hub.post(
            "/api/v1/engine/overrides",
            json={
                "reason": "fixture test override",
                "account_ref": "fixture-owner-acct",
                "pool_id": pool_id,
                "task_id": task_id,
                "ttl_seconds": 300,
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()["override_id"]

    def test_v5_to_v6_migration_preserves_rows_and_adds_handoff_and_param_columns(self) -> None:
        db_path = self.root / "legacy_v5.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            for ver, name, sql in MIGRATIONS:
                if ver <= 5:
                    conn.executescript(sql)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, '2026-12-07T00:00:00Z')",
                        (ver, name),
                    )
            conn.execute(
                """
                INSERT INTO tasks(
                    task_id, objective, context, acceptance_criteria_json, repo_ref, base_sha,
                    verify_cmd_id, status, dispatch_frozen, created_at, updated_at
                ) VALUES (
                    'task-v5-keep', 'keep v5 task', '', '["ok"]', 'repo', 'base123',
                    '', 'OPEN', 0, '2026-12-07T00:00:00Z', '2026-12-07T00:00:00Z'
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        eng = V1ControlEngine(db_path)
        self.addCleanup(eng.close)
        self.assertEqual(eng.schema_version, CURRENT_SCHEMA_VERSION)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 6)

        att_cols = {r["name"] for r in eng._conn.execute("PRAGMA table_info(attempts)").fetchall()}
        for col in (
            "client_entrypoint",
            "observed_model",
            "observed_effort",
            "observed_provider",
            "param_verification_status",
            "param_evidence_ref",
            "handoff_id",
        ):
            self.assertIn(col, att_cols)

        ho_table = eng._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='handoffs'"
        ).fetchone()
        self.assertIsNotNone(ho_table)
        self.assertEqual(eng.get_task("task-v5-keep")["objective"], "keep v5 task")

    def test_client_capabilities_matrix_and_no_silent_fallback(self) -> None:
        res = self.hub.get("/api/v1/engine/client-capabilities", headers=self._owner_headers())
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["no_silent_fallback"])
        by_id = {ep["entrypoint_id"]: ep for ep in body["entrypoints"]}

        # Current ChatGPT desktop session MUST stay separate from local Codex CLI
        self.assertIn("chatgpt_desktop_session", by_id)
        self.assertIn("codex_cli_exec", by_id)
        self.assertFalse(by_id["chatgpt_desktop_session"]["capabilities"]["active_wake"]["supported"])
        self.assertEqual(by_id["chatgpt_desktop_session"]["capabilities"]["active_wake"]["verification"], "pending")
        self.assertTrue(by_id["codex_cli_exec"]["capabilities"]["active_wake"]["supported"])

        # DeepSeek Webhook vs Headless CLI differences explicitly represented
        self.assertFalse(by_id["deepseek_harness_webhook"]["capabilities"]["resume_session"]["supported"])
        self.assertFalse(by_id["deepseek_harness_webhook"]["capabilities"]["select_effort"]["supported"])
        self.assertTrue(by_id["deepseek_harness_headless"]["capabilities"]["resume_session"]["supported"])
        self.assertTrue(by_id["deepseek_harness_headless"]["capabilities"]["select_effort"]["supported"])

        # Unsupported entrypoint/effort combinations MUST fail loudly without silent fallback
        with self.assertRaisesRegex(ValueError, "CAPABILITY_UNSUPPORTED"):
            validate_client_entrypoint(
                "chatgpt_desktop_session",
                required_capabilities=("active_wake",),
                model_id="gpt-6.2-sol",
            )
        with self.assertRaisesRegex(ValueError, "CAPABILITY_UNSUPPORTED"):
            validate_client_entrypoint(
                "deepseek_harness_webhook",
                required_capabilities=("active_wake", "select_model", "select_effort"),
                model_id="deepseek-v4.1-flash-1017",
                effort="high",
            )
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_EFFORT_FOR_ENTRYPOINT"):
            validate_client_entrypoint(
                "codex_cli_exec",
                required_capabilities=("active_wake", "select_model", "select_effort"),
                model_id="gpt-6-luna",
                effort="ultra",
            )

    def test_requested_vs_observed_param_audit_and_unknown_when_unverifiable(self) -> None:
        task = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Param audit fixture", "repo_ref": "sample", "base_sha": "aaa1111"},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(task["task_id"])
        disp = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": task["task_id"],
                "model": "gemini-neon",
                "effort": "high",
                "override_id": ov,
                "client_entrypoint": "antigravity_agentapi",
            },
            headers=self._owner_headers("ho-param-audit-01"),
        )
        self.assertEqual(disp.status_code, 201, disp.text)
        att = disp.json()["attempt"]
        self.assertEqual(att["client_entrypoint"], "antigravity_agentapi")
        self.assertEqual(att["observed_model"], "UNKNOWN")
        self.assertEqual(att["observed_effort"], "UNKNOWN")
        self.assertEqual(att["param_verification_status"], "UNKNOWN")

        # 1. Unverifiable evidence MUST remain UNKNOWN (never copy requested values!)
        r_unk = self.hub.post(
            f"/api/v1/engine/attempts/{att['attempt_id']}/param-evidence",
            json={"dispatch_id": att["dispatch_id"], "observed_model": None, "observed_effort": None},
            headers=self._owner_headers(),
        )
        self.assertEqual(r_unk.status_code, 200)
        self.assertEqual(r_unk.json()["attempt"]["observed_model"], "UNKNOWN")
        self.assertEqual(r_unk.json()["attempt"]["param_verification_status"], "UNKNOWN")

        # 2. Matching observed model + effort -> MATCHED
        r_ok = self.hub.post(
            f"/api/v1/engine/attempts/{att['attempt_id']}/param-evidence",
            json={
                "dispatch_id": att["dispatch_id"],
                "observed_model": "gemini-4-neon-high",
                "observed_effort": "high",
                "observed_provider": "google_ai_pro",
                "evidence_ref": "fixture://transcript/step-1",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["attempt"]["param_verification_status"], "MATCHED")

        # 3. Effort deviation -> DEVIATED; family mismatch -> MISMATCH
        r_dev = self.hub.post(
            f"/api/v1/engine/attempts/{att['attempt_id']}/param-evidence",
            json={"dispatch_id": att["dispatch_id"], "observed_model": "gemini-4-neon-medium", "observed_effort": "medium"},
            headers=self._owner_headers(),
        )
        self.assertEqual(r_dev.json()["attempt"]["param_verification_status"], "DEVIATED")

        r_bad = self.hub.post(
            f"/api/v1/engine/attempts/{att['attempt_id']}/param-evidence",
            json={"dispatch_id": att["dispatch_id"], "observed_model": "gemini-4-hydrogen-medium", "observed_effort": "medium"},
            headers=self._owner_headers(),
        )
        self.assertEqual(r_bad.json()["attempt"]["param_verification_status"], "MISMATCH")

    def test_in_flight_handoff_requires_reconcile_enforces_single_writer_and_resumes_cleanly(self) -> None:
        eng: V1ControlEngine = self.hub_app.state.v1_engine
        task = self.hub.post(
            "/api/v1/engine/tasks",
            json={
                "objective": "Handoff reconciliation & single-writer fixture",
                "repo_ref": "sample",
                "base_sha": "base0001",
                "acceptance_criteria": ["离线单测通过", "不修改外部工作区"],
            },
            headers=self._owner_headers(),
        ).json()
        tid = task["task_id"]

        old_sess = eng.bind_session(
            adapter_id="antigravity_agentapi",
            provider_account_ref="fixture-google-pro",
            external_session_ref="ext-sess-old-01",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
        )
        new_sess = eng.bind_session(
            adapter_id="antigravity_agentapi",
            provider_account_ref="fixture-google-pro",
            external_session_ref="ext-sess-new-02",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="xhigh",
        )

        ov1 = self._grant_override(tid)
        d1 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-neon",
                "effort": "high",
                "workspace_path": str(self.root / "wt-shared"),
                "override_id": ov1,
                "session_id": old_sess["session_id"],
                "client_entrypoint": "antigravity_agentapi",
            },
            headers=self._owner_headers("ho-disp-orig-01"),
        )
        self.assertEqual(d1.status_code, 201, d1.text)
        att1 = d1.json()["attempt"]

        # Request handoff while Attempt 1 is STILL in-flight -> PENDING_RECONCILE, original lease kept!
        req_ho = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/handoffs",
            json={
                "from_attempt_id": att1["attempt_id"],
                "trigger_reason": "CONTEXT_LIMIT",
                "trigger_detail": "上下文接近限制，需安全交接至新会话并升级至 xhigh",
                "verified_progress": ["已完成迁移脚本与单元测试骨架"],
                "evidence_refs": ["fixture://events/seq-1"],
                "todos": ["补齐恢复路径断言并跑全量回归"],
                "next_step": "先核对工作区 HEAD 为 cand2222，再补全恢复测试",
                "requested_model": "gemini-neon",
                "requested_effort": "xhigh",
                "requested_client_entrypoint": "antigravity_agentapi",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(req_ho.status_code, 202, req_ho.text)
        ho = req_ho.json()["handoff"]
        self.assertEqual(ho["status"], "PENDING_RECONCILE")
        self.assertEqual(req_ho.json()["from_attempt"]["status"], "RECONCILING")
        self.assertTrue(req_ho.json()["from_attempt"]["cancel_requested"])
        # Original lease STILL held by task!
        self.assertEqual(eng.get_task(tid)["active_attempt_id"], att1["attempt_id"])
        self.assertTrue(ho["packet"]["require_repo_confirmation_before_continue"])
        self.assertNotIn("thinking", json.dumps(ho["packet"]))

        # Resuming BEFORE reconciliation MUST be rejected (no dual-session write!)
        early = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={
                "confirmed_repo_sha": "base0001",
                "to_session_id": new_sess["session_id"],
            },
            headers=self._owner_headers("ho-resume-early-01"),
        )
        self.assertEqual(early.status_code, 409)
        self.assertEqual(early.json()["code"], "HANDOFF_RECONCILE_REQUIRED")

        # Reconcile original attempt at safe checkpoint -> releases lease, handoff becomes READY
        rec = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/reconcile",
            json={
                "resolution": "CANCELLED_SAFE_CHECKPOINT",
                "reason": "old session stopped cleanly after commit cand2222",
                "candidate_commit_sha": "cand2222",
                "evidence_ref": "fixture://reconcile/cand2222",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(rec.status_code, 200, rec.text)
        self.assertEqual(rec.json()["handoff"]["status"], "READY")
        self.assertEqual(rec.json()["from_attempt"]["status"], "CANCELLED")
        self.assertIsNone(eng.get_task(tid)["active_attempt_id"])

        # Repo mismatch rejected
        bad_sha = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={"confirmed_repo_sha": "wrong999", "to_session_id": new_sess["session_id"]},
            headers=self._owner_headers("ho-resume-badsha"),
        )
        self.assertEqual(bad_sha.status_code, 409)
        self.assertEqual(bad_sha.json()["code"], "HANDOFF_REPO_MISMATCH")

        # Reusing old session rejected
        same_sess = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={"confirmed_repo_sha": "cand2222", "to_session_id": old_sess["session_id"]},
            headers=self._owner_headers("ho-resume-samesess"),
        )
        self.assertEqual(same_sess.status_code, 409)
        self.assertEqual(same_sess.json()["code"], "HANDOFF_SAME_SESSION_FORBIDDEN")

        # Missing quota override rejected (quota gate re-checked before switching effort!)
        no_ov = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={"confirmed_repo_sha": "cand2222", "to_session_id": new_sess["session_id"]},
            headers=self._owner_headers("ho-resume-noov"),
        )
        self.assertEqual(no_ov.status_code, 403)
        self.assertEqual(no_ov.json()["code"], "QUOTA_UNKNOWN")

        # Switching to PAUSED Claude rejected
        paused = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={"confirmed_repo_sha": "cand2222", "model": "claude-sonnet-5.5", "to_session_id": new_sess["session_id"]},
            headers=self._owner_headers("ho-resume-paused"),
        )
        self.assertEqual(paused.status_code, 403)
        self.assertEqual(paused.json()["code"], "MODEL_PAUSED")

        # Resume with fresh override, confirmed SHA, and new session -> succeeds & preserves workspace!
        ov2 = self._grant_override(tid)
        ok_resume = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={
                "confirmed_repo_sha": "cand2222",
                "override_id": ov2,
                "to_session_id": new_sess["session_id"],
            },
            headers=self._owner_headers("ho-resume-ok-01"),
        )
        self.assertEqual(ok_resume.status_code, 201, ok_resume.text)
        res_body = ok_resume.json()
        self.assertEqual(res_body["outcome"], "ACCEPTED")
        self.assertEqual(res_body["handoff"]["status"], "RESUMED")
        self.assertEqual(res_body["handoff"]["from_external_session_ref"], "ext-sess-old-01")
        self.assertEqual(res_body["handoff"]["to_external_session_ref"], "ext-sess-new-02")
        self.assertEqual(res_body["handoff"]["repo_confirmed_sha"], "cand2222")
        self.assertEqual(res_body["attempt"]["handoff_id"], ho["handoff_id"])
        self.assertEqual(res_body["attempt"]["effort"], "xhigh")
        self.assertEqual(res_body["attempt"]["workspace_path"], str(self.root / "wt-shared"))

        # Idempotent retry with same dispatch_id returns ALREADY_ACCEPTED
        dup_resume = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
            json={
                "confirmed_repo_sha": "cand2222",
                "override_id": ov2,
                "to_session_id": new_sess["session_id"],
            },
            headers=self._owner_headers("ho-resume-ok-01"),
        )
        self.assertEqual(dup_resume.status_code, 200)
        self.assertEqual(dup_resume.json()["outcome"], "ALREADY_ACCEPTED")

        # Audit trail contains full recoverable handoff sequence
        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=self._owner_headers()).json()
        ev_types = [e["event_type"] for e in detail["events"]]
        self.assertIn("handoff.pending_reconcile", ev_types)
        self.assertIn("handoff.reconciled", ev_types)
        self.assertIn("handoff.resumed", ev_types)
        self.assertEqual(len(detail["handoffs"]), 1)

    def test_private_thought_fields_rejected_from_handoff_packets(self) -> None:
        with self.assertRaisesRegex(ValueError, "FORBIDDEN_PRIVATE_EVIDENCE"):
            assert_no_private_thought_fields({"verified_progress": [{"thinking": "secret"}]})
        with self.assertRaisesRegex(ValueError, "FORBIDDEN_PRIVATE_EVIDENCE"):
            assert_no_private_thought_fields({"encrypted_content": "opaque"})


if __name__ == "__main__":
    unittest.main()
