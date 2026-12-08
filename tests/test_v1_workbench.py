"""S1-04 acceptance tests: 8770 workbench 3 V1 panels, auth/CSRF, gate audit,
rejection of merge before verification, and approval invalidation after SHA/evidence change."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "s104-owner-secret-token-" + "a" * 24
BRIDGE_TOKEN = "s104-bridge-secret-token-" + "b" * 24


class V1WorkbenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "hub"
        self.boot = self.root / "boot"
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
            state_dir=self.state,
            bootstrap_dir=self.boot,
            require_default_leader=False,
            owner_token=OWNER_TOKEN,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _login_session(self, code: str = "s104-otp-bootstrap-0001") -> dict[str, str]:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def _owner_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}

    def _bridge_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {BRIDGE_TOKEN}"}

    def test_workbench_has_three_v1_panels_and_preserves_legacy_and_csp(self) -> None:
        r_root = self.hub.get("/")
        self.assertEqual(r_root.status_code, 200)
        html = r_root.text
        for panel_id in ("v1-tasks-panel", "v1-pools-panel", "v1-ops-panel", "v1-merge-form", "v1-override-form"):
            self.assertIn(panel_id, html)
        self.assertIn("default-src 'self'", r_root.headers.get("content-security-policy", ""))
        self.assertEqual(r_root.headers.get("cache-control"), "no-store")

        r_js = self.hub.get("/workbench.js")
        self.assertEqual(r_js.status_code, 200)
        self.assertIn("loadV1Overview", r_js.text)

        r_legacy = self.hub.get("/legacy")
        self.assertEqual(r_legacy.status_code, 200)
        self.assertIn("text/html", r_legacy.headers.get("content-type", ""))

    def test_v2_shell_has_8_nav_items_default_overview_dual_theme_and_confirm_guard(self) -> None:
        html = self.hub.get("/").text
        js = self.hub.get("/workbench.js").text
        css = self.hub.get("/workbench.css").text

        # Exact 8 navigation items in PRD 5.2 order
        nav_labels = ["工作台", "项目中心", "任务中心", "团队成员", "额度中心", "审批中心", "运行与审计", "设置"]
        positions = [html.index(f"<span>{label}</span>") for label in nav_labels]
        self.assertEqual(positions, sorted(positions))

        # No Workspace switcher or 开发组织 label
        self.assertNotIn("开发组织", html)
        self.assertNotIn("Workspace", html)

        # Default homepage is Operations Overview, not Task Center
        self.assertIn('id="nav-overview" type="button" class="v2-nav-item" role="tab" aria-selected="true"', html)
        self.assertIn('<section id="view-overview" class="view-section"', html)
        self.assertNotIn('<section id="view-overview" class="view-section" aria-label="工作台 · 团队运营总览" hidden>', html)
        self.assertIn('<section id="v1-tasks-panel" class="view-section" aria-label="任务中心" hidden>', html)

        # Dual theme tokens (porcelain + obsidian) and deep-teal sidebar + preview-confirm modal
        self.assertIn('html[data-theme="porcelain"]', css)
        self.assertIn('html[data-theme="obsidian"]', css)
        self.assertIn("--sidebar-bg:", css)
        self.assertIn('id="confirm-action-modal"', html)
        self.assertIn("requestActionConfirm", js)
        # Hardcoded gemini-neon dispatch removed in favor of dynamic profile picker
        self.assertNotIn('model: "gemini-neon"', js)
        # Partial approval source honesty & reconcile-timeouts confirm guard
        self.assertIn("总量未知", js)
        self.assertIn("确认检查超时卡住任务", js)
        self.assertIn('id="ops-reconcile-notice"', html)

    def test_auth_csrf_and_gate_override_audit_flow(self) -> None:
        # Unauthenticated overview / events rejected
        self.assertEqual(self.hub.get("/api/v1/engine/overview").status_code, 401)
        self.assertEqual(self.hub.get("/api/v1/engine/events").status_code, 401)

        sess = self._login_session("s104-otp-bootstrap-0002")

        # Cross-origin & missing CSRF rejected with 403
        self.assertEqual(
            self.hub.post("/api/v1/engine/tasks", json={"objective": "bad origin"}, headers={"Origin": "http://evil.local", "X-CSRF-Token": sess["X-CSRF-Token"]}).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post("/api/v1/engine/tasks", json={"objective": "no csrf"}, headers={"Origin": ORIGIN}).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post("/api/v1/engine/reconcile-timeouts", json={}, headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong"}).status_code,
            403,
        )

        # Create V1 task with valid session + CSRF
        t_res = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "S1-04 gate audit test", "repo_ref": "meowlauncher", "base_sha": "f67848a", "verify_cmd_id": "test_resource_filters"},
            headers=sess,
        )
        self.assertEqual(t_res.status_code, 201, t_res.text)
        tid = t_res.json()["task_id"]

        # Pool is UNKNOWN -> auto-dispatch blocked and audited
        blocked = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess, "Idempotency-Key": "s104-disp-unk-01"},
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "QUOTA_UNKNOWN")

        # Non-Owner session cannot grant override; Owner token grants audited one-time override
        ov_payload = {"task_id": tid, "pool_id": "gemini", "account_ref": "google-ai-pro", "reason": "Owner verified manual start"}
        self.assertEqual(self.hub.post("/api/v1/engine/overrides", json=ov_payload, headers=sess).status_code, 403)
        ov_ok = self.hub.post("/api/v1/engine/overrides", json=ov_payload, headers=self._owner_headers())
        self.assertEqual(ov_ok.status_code, 201, ov_ok.text)
        ov_id = ov_ok.json()["override_id"]

        # Overview reflects real server-computed pools, overrides, and audit events
        ov_view = self.hub.get("/api/v1/engine/overview", headers=sess)
        self.assertEqual(ov_view.status_code, 200)
        data = ov_view.json()
        gemini_pool = next(p for p in data["pools"] if p["pool_id"] == "gemini")
        self.assertEqual(gemini_pool["effective_availability"], "UNKNOWN")
        self.assertTrue(any(o["override_id"] == ov_id for o in data["overrides"]))
        self.assertTrue(any(e["event_type"] == "gate.override_granted" for e in data["events"]))
        self.assertTrue(any(e["event_type"] == "audit.rejected" for e in data["events"]))

    def test_rejects_merge_before_verification_and_invalidates_stale_sha_or_evidence_approval(self) -> None:
        engine = self.hub_app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        sess = self._login_session("s104-otp-bootstrap-0003")

        # 1. Create & dispatch task
        tid = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Approval binding check", "repo_ref": "meowlauncher", "base_sha": "f67848a", "verify_cmd_id": "test_resource_filters"},
            headers=sess,
        ).json()["task_id"]
        att1 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess, "Idempotency-Key": "s104-disp-appr-01"},
        ).json()["attempt"]
        sha1 = "1111111111111111111111111111111111111111"

        # 2. Client submits candidate SHA (SUBMITTED, NOT yet VERIFIED)
        rep = self.hub.post(
            "/api/v1/engine/reports",
            json={
                "task_id": tid,
                "attempt_id": att1["attempt_id"],
                "dispatch_id": att1["dispatch_id"],
                "report_id": "s104-rep-01",
                "event_type": "SUBMITTED",
                "commit_sha": sha1,
            },
            headers=self._bridge_headers(),
        )
        self.assertEqual(rep.status_code, 200)

        # 3. Owner merge approval BEFORE Verifier passes MUST be rejected (409 TASK_NOT_VERIFIED)
        pre_merge = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/approve-merge",
            json={
                "attempt_id": att1["attempt_id"],
                "commit_sha": sha1,
                "evidence_ref": "evidence/ev1.json",
                "merged_sha": "9999999999999999999999999999999999999999",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(pre_merge.status_code, 409)
        self.assertEqual(pre_merge.json()["code"], "TASK_NOT_VERIFIED")

        # 4. Verifier passes attempt 1 at (sha1, evidence/ev1.json)
        engine.record_verification(
            actor="verifier",
            task_id=tid,
            attempt_id=att1["attempt_id"],
            commit_sha=sha1,
            verify_cmd_id="test_resource_filters",
            exit_code=0,
            evidence_ref="evidence/ev1.json",
            log_summary="10 tests OK",
        )

        # 5. Owner reopens task -> a newer attempt 2 is verified at (sha2, evidence/ev2.json)
        reopen = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/reopen",
            json={"reason": "need extra edge case before merge"},
            headers=self._owner_headers(),
        )
        self.assertEqual(reopen.status_code, 200)
        self.assertEqual(reopen.json()["status"], "OPEN")

        att2 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess, "Idempotency-Key": "s104-disp-appr-02"},
        ).json()["attempt"]
        sha2 = "2222222222222222222222222222222222222222"
        self.hub.post(
            "/api/v1/engine/reports",
            json={
                "task_id": tid,
                "attempt_id": att2["attempt_id"],
                "dispatch_id": att2["dispatch_id"],
                "report_id": "s104-rep-02",
                "event_type": "SUBMITTED",
                "commit_sha": sha2,
            },
            headers=self._bridge_headers(),
        )
        engine.record_verification(
            actor="verifier",
            task_id=tid,
            attempt_id=att2["attempt_id"],
            commit_sha=sha2,
            verify_cmd_id="test_resource_filters",
            exit_code=0,
            evidence_ref="evidence/ev2.json",
            log_summary="11 tests OK",
        )

        # 6. Old approval referencing att1/sha1/ev1 OR mismatched evidence/SHA MUST be rejected (409 STALE_APPROVAL)
        for bad_binding in (
            {"attempt_id": att1["attempt_id"], "commit_sha": sha1, "evidence_ref": "evidence/ev1.json"},
            {"attempt_id": att2["attempt_id"], "commit_sha": sha1, "evidence_ref": "evidence/ev2.json"},
            {"attempt_id": att2["attempt_id"], "commit_sha": sha2, "evidence_ref": "evidence/ev1.json"},
        ):
            stale = self.hub.post(
                f"/api/v1/engine/tasks/{tid}/approve-merge",
                json={**bad_binding, "merged_sha": "8888888888888888888888888888888888888888"},
                headers=self._owner_headers(),
            )
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()["code"], "STALE_APPROVAL")

        # 7. Non-Owner session cannot approve merge even with exact binding
        non_owner = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/approve-merge",
            json={
                "attempt_id": att2["attempt_id"],
                "commit_sha": sha2,
                "evidence_ref": "evidence/ev2.json",
                "merged_sha": "8888888888888888888888888888888888888888",
            },
            headers=sess,
        )
        self.assertEqual(non_owner.status_code, 403)

        # 8. Exact verified binding with Owner token succeeds -> MERGED
        ok_merge = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/approve-merge",
            json={
                "attempt_id": att2["attempt_id"],
                "commit_sha": sha2,
                "evidence_ref": "evidence/ev2.json",
                "merged_sha": "8888888888888888888888888888888888888888",
                "reason": "Owner verified final SHA",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(ok_merge.status_code, 200, ok_merge.text)
        self.assertEqual(ok_merge.json()["status"], "MERGED")
        self.assertEqual(ok_merge.json()["merged_sha"], "8888888888888888888888888888888888888888")

        # 9. Task detail returns full linked chain (task, attempts, approvals, events)
        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=sess).json()
        self.assertEqual(len(detail["approvals"]), 1)
        self.assertEqual(detail["approvals"][0]["commit_sha"], sha2)


if __name__ == "__main__":
    unittest.main()
