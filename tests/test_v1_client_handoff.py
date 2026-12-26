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
from meowteam.v1.engine import EngineError, V1ControlEngine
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
        self.assertGreaterEqual(CURRENT_SCHEMA_VERSION, 6)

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
        self.assertEqual(r_unk.status_code, 403, "owner is not the executor")
        # Continue checking the internal adapter contract, independent of HTTP identity.
        record = self.hub_app.state.v1_engine.record_attempt_param_evidence
        for model, effort, expected in [(None, None, "UNKNOWN"), ("gemini-4-neon-high", "high", "MATCHED"),
                                        ("gemini-4-neon-medium", "medium", "DEVIATED"),
                                        ("gemini-4-hydrogen-medium", "medium", "MISMATCH")]:
            res = record(attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                         observed_model=model, observed_effort=effort)
            self.assertEqual(res["attempt"]["param_verification_status"], expected)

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

        # Platform-controlled local runner holds a scoped stop credential and records stop ONLY after observing exit
        stop_cred = eng.issue_runner_stop_credential(
            adapter_id="antigravity_agentapi",
            task_id=tid,
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
        )
        stop_ev = eng.record_attempt_stop_confirmation(
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            client_state="STOPPED",
            evidence_ref="fixture://stop/ext-sess-old-01",
            adapter_token=stop_cred["adapter_token"],
        )
        self.assertTrue(stop_ev["confirmed"])
        self.assertEqual(stop_ev["verified_by"], "antigravity_agentapi")
        rec = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/reconcile",
            json={
                "resolution": "CANCELLED_SAFE_CHECKPOINT",
                "reason": "old session stopped cleanly after commit cand2222",
                "candidate_commit_sha": "cand2222",
                "evidence_ref": "fixture://reconcile/cand2222",
                "stop_evidence_event_id": stop_ev["stop_evidence_event_id"],
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(rec.status_code, 200, rec.text)
        self.assertEqual(rec.json()["outcome"], "RECONCILED")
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

    def test_active_old_session_cannot_be_taken_over_via_reconcile_and_resume(self) -> None:
        import hashlib
        import time

        eng: V1ControlEngine = self.hub_app.state.v1_engine
        task = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Active session takeover guard", "repo_ref": "sample", "base_sha": "base9901"},
            headers=self._owner_headers(),
        ).json()
        tid = task["task_id"]
        real_sess_tok = "sess-secret-token-guard-" + "c" * 16
        old_sess = eng.bind_session(
            adapter_id="antigravity_agentapi",
            provider_account_ref="fixture-google-pro",
            external_session_ref="ext-active-old-01",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
            session_token=real_sess_tok,
        )
        new_sess = eng.bind_session(
            adapter_id="antigravity_agentapi",
            provider_account_ref="fixture-google-pro",
            external_session_ref="ext-active-new-02",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
        )
        ov1 = self._grant_override(tid)
        att1 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-neon",
                "effort": "high",
                "workspace_path": str(self.root / "wt-guard"),
                "override_id": ov1,
                "session_id": old_sess["session_id"],
            },
            headers=self._owner_headers("ho-guard-disp-01"),
        ).json()["attempt"]

        ho = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/handoffs",
            json={
                "from_attempt_id": att1["attempt_id"],
                "trigger_reason": "CONTEXT_LIMIT",
                "next_step": "Wait for old attempt stop proof before resuming",
            },
            headers=self._owner_headers(),
        ).json()["handoff"]
        self.assertEqual(ho["status"], "PENDING_RECONCILE")

        # 1. Self-filled STOPPED dict sent directly to 8770 /reconcile MUST be rejected (422) and lease preserved!
        self_filled = self.hub.post(
            f"/api/v1/engine/handoffs/{ho['handoff_id']}/reconcile",
            json={
                "resolution": "CANCELLED_SAFE_CHECKPOINT",
                "reason": "caller forged STOPPED payload directly",
                "stop_confirmation": {
                    "attempt_id": att1["attempt_id"],
                    "dispatch_id": att1["dispatch_id"],
                    "client_state": "STOPPED",
                    "verified_by": "self_forged",
                    "evidence_ref": "fixture://forged/stop",
                },
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(self_filled.status_code, 422, self_filled.text)
        self.assertEqual(eng.get_handoff(ho["handoff_id"])["status"], "PENDING_RECONCILE")
        self.assertEqual(eng.get_task(tid)["active_attempt_id"], att1["attempt_id"])

        # 2. Browser Leader session cookie CANNOT forge /attempts/{id}/stop-confirmation (403)
        otp = "ho-leader-cookie-otp-01"
        digest = hashlib.sha256(otp.encode("utf-8")).hexdigest()
        (self.root / "boot" / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}), encoding="utf-8"
        )
        ex = self.hub.post("/api/hub/session/exchange", json={"code": otp}, headers={"Origin": ORIGIN})
        self.assertEqual(ex.status_code, 200)
        leader_cookie_hdrs = {"Origin": ORIGIN, "X-CSRF-Token": ex.json()["csrf_token"]}
        forged_cookie_stop = self.hub.post(
            f"/api/v1/engine/attempts/{att1['attempt_id']}/stop-confirmation",
            json={
                "dispatch_id": att1["dispatch_id"],
                "client_state": "STOPPED",
                "evidence_ref": "fixture://forged/cookie",
            },
            headers=leader_cookie_hdrs,
        )
        self.assertEqual(forged_cookie_stop.status_code, 403, forged_cookie_stop.text)

        # 3. Normal Owner/Leader Bearer token CANNOT self-issue stop confirmation (403)
        forged_bearer_stop = self.hub.post(
            f"/api/v1/engine/attempts/{att1['attempt_id']}/stop-confirmation",
            json={
                "dispatch_id": att1["dispatch_id"],
                "client_state": "STOPPED",
                "evidence_ref": "fixture://forged/owner-bearer",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(forged_bearer_stop.status_code, 403, forged_bearer_stop.text)

        # Even stuffing Owner Bearer into X-Meow-Adapter-Token is rejected (403 ADAPTER_AUTH_REQUIRED)
        forged_owner_as_adapter = self.hub.post(
            f"/api/v1/engine/attempts/{att1['attempt_id']}/stop-confirmation",
            json={
                "dispatch_id": att1["dispatch_id"],
                "client_state": "STOPPED",
                "evidence_ref": "fixture://forged/owner-as-adapter",
            },
            headers={"Origin": ORIGIN, "X-Meow-Adapter-Token": OWNER_TOKEN},
        )
        self.assertEqual(forged_owner_as_adapter.status_code, 403, forged_owner_as_adapter.text)
        self.assertEqual(forged_owner_as_adapter.json()["code"], "ADAPTER_AUTH_REQUIRED")

        # 4. Original worker session token CANNOT self-attest process stop (in ANY header combination -> 403)!
        for sess_hdrs in (
            {**self._owner_headers(), "X-Session-Token": real_sess_tok},
            {"Origin": ORIGIN, "Authorization": f"Bearer {real_sess_tok}"},
            {"Origin": ORIGIN, "X-Meow-Adapter-Token": real_sess_tok},
            {"Origin": ORIGIN, "Authorization": f"Adapter {real_sess_tok}"},
        ):
            forged_sess_stop = self.hub.post(
                f"/api/v1/engine/attempts/{att1['attempt_id']}/stop-confirmation",
                json={
                    "dispatch_id": att1["dispatch_id"],
                    "client_state": "STOPPED",
                    "evidence_ref": "fixture://forged/session-self-attest",
                },
                headers=sess_hdrs,
            )
            self.assertEqual(forged_sess_stop.status_code, 403, forged_sess_stop.text)

        # 5. Caller CANNOT supply `adapter_source` in payload (422 StrictModel rejection, even with valid adapter cred!)
        att1_cred = eng.issue_runner_stop_credential(
            adapter_id="antigravity_agentapi",
            task_id=tid,
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
        )
        forged_source_field = self.hub.post(
            f"/api/v1/engine/attempts/{att1['attempt_id']}/stop-confirmation",
            json={
                "dispatch_id": att1["dispatch_id"],
                "client_state": "STOPPED",
                "evidence_ref": "fixture://forged/source-field",
                "adapter_source": "codex_cli_adapter",
            },
            headers={"Origin": ORIGIN, "X-Meow-Adapter-Token": att1_cred["adapter_token"]},
        )
        self.assertEqual(forged_source_field.status_code, 422, forged_source_field.text)

        # 6. Unbound Attempt (session_id IS NULL) STILL rejects Owner Bearer, bogus token, AND cross-task adapter cred!
        t_unbound = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Unbound attempt stop guard", "repo_ref": "sample", "base_sha": "base9902"},
            headers=self._owner_headers(),
        ).json()
        now_iso = eng._now_iso()
        unbound_att_id = "att-unbound-guard-01"
        with eng._tx() as conn:
            conn.execute(
                """
                INSERT INTO attempts(
                    attempt_id, task_id, session_id, dispatch_id, request_hash,
                    pool_id, model_id, effort, status, cancel_requested,
                    workspace_path, lease_expires_at, infra_heartbeat_at,
                    client_entrypoint, created_at, updated_at
                ) VALUES (?, ?, NULL, 'disp-unbound-guard-01', 'hash-unbound-01', 'work_codex', 'gpt-6.2-sol', 'medium', 'DISPATCHING', 0, '', ?, ?, 'codex_cli_exec', ?, ?)
                """,
                (unbound_att_id, t_unbound["task_id"], eng._now() + 300, eng._now(), now_iso, now_iso),
            )
            conn.execute("UPDATE tasks SET active_attempt_id=?, updated_at=? WHERE task_id=?", (unbound_att_id, now_iso, t_unbound["task_id"]))
        self.assertIsNone(eng.get_attempt(unbound_att_id)["session_id"])

        # 6a. Normal Owner Bearer rejected on unbound attempt
        unbound_bearer = self.hub.post(
            f"/api/v1/engine/attempts/{unbound_att_id}/stop-confirmation",
            json={
                "dispatch_id": "disp-unbound-guard-01",
                "client_state": "STOPPED",
                "evidence_ref": "fixture://forged/unbound-bearer",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(unbound_bearer.status_code, 403, unbound_bearer.text)

        # 6b. Cross-task/cross-attempt adapter credential (issued for att1) rejected on unbound_att (403 ADAPTER_SCOPE_MISMATCH)
        unbound_wrong_scope = self.hub.post(
            f"/api/v1/engine/attempts/{unbound_att_id}/stop-confirmation",
            json={
                "dispatch_id": "disp-unbound-guard-01",
                "client_state": "STOPPED",
                "evidence_ref": "fixture://forged/cross-scope",
            },
            headers={"Origin": ORIGIN, "X-Meow-Adapter-Token": att1_cred["adapter_token"]},
        )
        self.assertEqual(unbound_wrong_scope.status_code, 403, unbound_wrong_scope.text)
        self.assertEqual(unbound_wrong_scope.json()["code"], "ADAPTER_SCOPE_MISMATCH")

        # 7. Real scoped adapter reporting ACTIVE / UNKNOWN / CANCEL_REQUESTED does NOT create attempt.stop_confirmed
        for non_stop in ("ACTIVE", "UNKNOWN", "CANCEL_REQUESTED"):
            r_ns = self.hub.post(
                f"/api/v1/engine/attempts/{att1['attempt_id']}/stop-confirmation",
                json={
                    "dispatch_id": att1["dispatch_id"],
                    "client_state": non_stop,
                    "evidence_ref": f"fixture://probe/{non_stop.lower()}",
                },
                headers={"Origin": ORIGIN, "X-Meow-Adapter-Token": att1_cred["adapter_token"]},
            )
            self.assertEqual(r_ns.status_code, 200)
            self.assertFalse(r_ns.json()["confirmed"])
            self.assertIsNone(r_ns.json()["stop_evidence_event_id"])
            self.assertEqual(r_ns.json()["verified_by"], "antigravity_agentapi")

        # 8. Calling /reconcile with NO stop event or with a non-stop/fabricated event ID is rejected (409 SOURCE_STOP_UNCONFIRMED)
        dispatched_ev_id = eng.list_events(task_id=tid)[-1]["event_id"]
        for bad_ev_id in ("", "ev-nonexistent-999", dispatched_ev_id):
            res = self.hub.post(
                f"/api/v1/engine/handoffs/{ho['handoff_id']}/reconcile",
                json={
                    "resolution": "CANCELLED_SAFE_CHECKPOINT",
                    "reason": "attempting reconcile without trusted stop event",
                    "stop_evidence_event_id": bad_ev_id,
                },
                headers=self._owner_headers(),
            )
            self.assertEqual(res.status_code, 409, res.text)
            self.assertEqual(res.json()["code"], "SOURCE_STOP_UNCONFIRMED")
            self.assertEqual(eng.get_handoff(ho["handoff_id"])["status"], "PENDING_RECONCILE")
            self.assertEqual(eng.get_attempt(att1["attempt_id"])["status"], "RECONCILING")
            self.assertEqual(eng.get_task(tid)["active_attempt_id"], att1["attempt_id"])

            res_resume = self.hub.post(
                f"/api/v1/engine/handoffs/{ho['handoff_id']}/resume",
                json={"confirmed_repo_sha": "base9901", "to_session_id": new_sess["session_id"]},
                headers=self._owner_headers(f"ho-guard-resume-{bad_ev_id[:8] or 'none'}"),
            )
            self.assertEqual(res_resume.status_code, 409)
            self.assertEqual(res_resume.json()["code"], "HANDOFF_RECONCILE_REQUIRED")

        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=self._owner_headers()).json()
        self.assertIn("handoff.reconcile_blocked", [e["event_type"] for e in detail["events"]])

    def test_verified_stop_confirmation_and_engine_terminal_state_allow_idempotent_resume(self) -> None:
        eng: V1ControlEngine = self.hub_app.state.v1_engine

        # Path A: Authenticated adapter records stop_confirmed with bound session token -> reconcile by event_id -> idempotent resume
        t1 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Stop confirmation idempotent resume", "repo_ref": "sample", "base_sha": "shaA111"},
            headers=self._owner_headers(),
        ).json()
        sess_tok_a = "sess-tok-a1-" + "d" * 16
        sess_a1 = eng.bind_session(
            adapter_id="codex_cli_adapter",
            provider_account_ref="fixture-openai",
            external_session_ref="ext-a1",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
            session_token=sess_tok_a,
        )
        ov_a1 = self._grant_override(t1["task_id"])
        att_a1 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": t1["task_id"],
                "model": "gemini-neon",
                "effort": "high",
                "override_id": ov_a1,
                "session_id": sess_a1["session_id"],
            },
            headers=self._owner_headers("ho-idem-a1"),
        ).json()["attempt"]
        ho_a = self.hub.post(
            f"/api/v1/engine/tasks/{t1['task_id']}/handoffs",
            json={"from_attempt_id": att_a1["attempt_id"], "trigger_reason": "PHASE_COMPLETED", "next_step": "Continue phase 2"},
            headers=self._owner_headers(),
        ).json()["handoff"]

        # Real platform-issued adapter credential scoped to (t1, att_a1, dispatch_id) derives adapter identity strictly from token
        cred_a1 = eng.issue_runner_stop_credential(
            adapter_id="codex_cli_adapter",
            task_id=t1["task_id"],
            attempt_id=att_a1["attempt_id"],
            dispatch_id=att_a1["dispatch_id"],
        )
        stop_rec = self.hub.post(
            f"/api/v1/engine/attempts/{att_a1['attempt_id']}/stop-confirmation",
            json={
                "dispatch_id": att_a1["dispatch_id"],
                "client_state": "STOPPED",
                "evidence_ref": "fixture://pid-exit/0",
            },
            headers={"Origin": ORIGIN, "X-Meow-Adapter-Token": cred_a1["adapter_token"]},
        )
        self.assertEqual(stop_rec.status_code, 200, stop_rec.text)
        self.assertEqual(stop_rec.json()["verified_by"], "codex_cli_adapter")
        stop_ev_id = stop_rec.json()["stop_evidence_event_id"]
        self.assertTrue(stop_ev_id)

        reconcile_body = {
            "resolution": "CANCELLED_SAFE_CHECKPOINT",
            "reason": "adapter verified process exit 0",
            "stop_evidence_event_id": stop_ev_id,
        }
        # Even a formerly valid, explicitly selected stop event is stale after a newer
        # native observation. Resume only after the new positive proof is recorded.
        status_url = f"/api/v1/engine/attempts/{att_a1['attempt_id']}/stop-confirmation"
        headers = {"Origin": ORIGIN, "X-Meow-Adapter-Token": cred_a1["adapter_token"]}
        status_body = {"dispatch_id": att_a1["dispatch_id"], "client_state": "RUNNING",
                       "evidence_ref": "fixture://still-running"}
        self.hub.post(status_url, json=status_body, headers=headers).raise_for_status()
        reconcile_url = f"/api/v1/engine/handoffs/{ho_a['handoff_id']}/reconcile"
        for event_id in (stop_ev_id, ""):
            rejected = self.hub.post(reconcile_url, json={**reconcile_body, "stop_evidence_event_id": event_id},
                                     headers=self._owner_headers())
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertEqual(rejected.json()["code"], "SOURCE_STOP_UNCONFIRMED")
        fresh = self.hub.post(status_url, json={**status_body, "client_state": "STOPPED",
                              "evidence_ref": "fixture://confirmed-exit"}, headers=headers)
        fresh.raise_for_status()
        stop_ev_id = fresh.json()["stop_evidence_event_id"]
        reconcile_body["stop_evidence_event_id"] = stop_ev_id
        rec1 = self.hub.post(f"/api/v1/engine/handoffs/{ho_a['handoff_id']}/reconcile", json=reconcile_body, headers=self._owner_headers())
        self.assertEqual(rec1.status_code, 200, rec1.text)
        self.assertEqual(rec1.json()["outcome"], "RECONCILED")
        self.assertEqual(rec1.json()["handoff"]["status"], "READY")
        self.assertEqual(rec1.json()["handoff"]["packet"]["stop_confirmation"]["basis"], "trusted_adapter_stop_event")
        self.assertEqual(rec1.json()["handoff"]["packet"]["stop_confirmation"]["stop_evidence_event_id"], stop_ev_id)

        # Idempotent retry of reconcile returns ALREADY_READY
        rec2 = self.hub.post(f"/api/v1/engine/handoffs/{ho_a['handoff_id']}/reconcile", json=reconcile_body, headers=self._owner_headers())
        self.assertEqual(rec2.status_code, 200, rec2.text)
        self.assertEqual(rec2.json()["outcome"], "ALREADY_READY")

        ov_a2 = self._grant_override(t1["task_id"])
        res1 = self.hub.post(
            f"/api/v1/engine/handoffs/{ho_a['handoff_id']}/resume",
            json={"confirmed_repo_sha": "shaA111", "override_id": ov_a2, "to_external_session_ref": "new-sess-a2"},
            headers=self._owner_headers("ho-idem-resume-a"),
        )
        self.assertEqual(res1.status_code, 201, res1.text)
        self.assertEqual(res1.json()["outcome"], "ACCEPTED")

        # Idempotent retry of resume returns ALREADY_ACCEPTED with exact same attempt_id
        res2 = self.hub.post(
            f"/api/v1/engine/handoffs/{ho_a['handoff_id']}/resume",
            json={"confirmed_repo_sha": "shaA111", "override_id": ov_a2, "to_external_session_ref": "new-sess-a2"},
            headers=self._owner_headers("ho-idem-resume-a"),
        )
        self.assertEqual(res2.status_code, 200, res2.text)
        self.assertEqual(res2.json()["outcome"], "ALREADY_ACCEPTED")
        self.assertEqual(res2.json()["attempt"]["attempt_id"], res1.json()["attempt"]["attempt_id"])

        # Release gemini's single slot from Path A before running Path B
        eng.fail_attempt(
            attempt_id=res1.json()["attempt"]["attempt_id"],
            dispatch_id=res1.json()["attempt"]["dispatch_id"],
            reason="path A completed in fixture",
            source="fixture",
        )

        # Path B: an advisory source cannot confirm a stop. A reconciled terminal state can.
        t2 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Engine terminal state handoff", "repo_ref": "sample", "base_sha": "shaB222"},
            headers=self._owner_headers(),
        ).json()
        ov_b1 = self._grant_override(t2["task_id"])
        att_b1 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": t2["task_id"], "model": "gemini-neon", "effort": "high", "override_id": ov_b1},
            headers=self._owner_headers("ho-idem-b1"),
        ).json()["attempt"]
        ho_b = self.hub.post(
            f"/api/v1/engine/tasks/{t2['task_id']}/handoffs",
            json={"from_attempt_id": att_b1["attempt_id"], "trigger_reason": "CONSECUTIVE_FAILURES", "next_step": "Retry in clean session"},
            headers=self._owner_headers(),
        ).json()["handoff"]
        self.assertEqual(ho_b["status"], "PENDING_RECONCILE")

        ids = dict(attempt_id=att_b1["attempt_id"], dispatch_id=att_b1["dispatch_id"])
        with self.assertRaises(EngineError) as denied:
            eng.receive_client_report(task_id=t2["task_id"], **ids, report_id="rep-cancel-confirmed-b1",
                                      event_type="CANCELLED", source="bridge_client")
        self.assertEqual(denied.exception.code, "AUTH_FAILED")
        eng.hold_uncertain_dispatch(**ids, source="fixture")
        eng.resolve_reconciliation(**ids, observed_status="CANCELLED", reason="offline adapter confirmed stop")
        rec_b = self.hub.post(
            f"/api/v1/engine/handoffs/{ho_b['handoff_id']}/reconcile",
            json={"resolution": "CANCELLED_SAFE_CHECKPOINT", "reason": "engine already holds terminal CANCELLED"},
            headers=self._owner_headers(),
        )
        self.assertEqual(rec_b.status_code, 200, rec_b.text)
        self.assertEqual(rec_b.json()["handoff"]["status"], "READY")
        self.assertEqual(rec_b.json()["handoff"]["packet"]["stop_confirmation"]["basis"], "engine_terminal_state")


if __name__ == "__main__":
    unittest.main()
