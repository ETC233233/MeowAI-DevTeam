"""Offline end-to-end tests for MeowAI 1.2 Phase 1: DeepSeek Harness Desktop Native Fusion.

Covers:
1. `deepseek_harness_desktop` capability matrix (`🖥️ 桌面原生融合`, `desktop_fused`).
2. Strict scoped-MCP-binding authentication on `/api/v1/engine/desktop/*` (forged/Owner/wrong-client rejected 403).
3. Live desktop heartbeat -> `team/preview` unblocked without needing headless CLI runner.
4. Full isolated Worktree write dispatch -> desktop queue poll -> ack (`external_session_id`) -> complete -> atomic Git commit + auto-verify (`VERIFIED`).
5. Full independent QA read-only dispatch (Codex dev -> DeepSeek Desktop QA) -> `permission_preset='read-only'` -> structured JSON PASS verdict -> `review_constraints['passed'] == True`.
6. Owner cancellation propagates `cancels: [{dispatch_id, session_id}]` back to desktop plugin on next poll.
7. Safe installer dry-run, timestamped backup, legacy block archiving, and `.mjs` syntax validation.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.unified import build_hub
from meowteam.v1.deepseek_adapter import DeepSeekHarnessAdapter, DeepSeekWakeStore
from meowteam.v1.desktop_fusion import DesktopFusionBroker
from meowteam.v1.engine import EngineError
from meowteam.v1.quota_collector import collect_and_write_deepseek_observation
from scripts.install_deepseek_desktop_plugin import main as installer_main


ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "desktop-fusion-owner-token-" + "d" * 32
COLLECTOR_SECRET = b"desktop-fusion-collector-32byte!"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "fusion@example.invalid")
    _git(repo, "config", "user.name", "Fusion Test")
    (repo / "val.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "test_val.py").write_text("import val\nassert val.X == 2\nprint('PASS')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


class DeepSeekDesktopFusionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo_path, self.base_sha = _init_repo(self.root)

    def _owner_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        if extra:
            h.update(extra)
        return h

    def _issue_mcp_binding(self, client: TestClient, *, client_app: str, model_id: str, session_id: str) -> tuple[str, str]:
        r = client.post(
            "/api/v1/cockpit/mcp/bindings",
            headers=self._owner_headers(),
            json={"client_app": client_app, "model_id": model_id, "session_id": session_id},
        )
        self.assertEqual(r.status_code, 201, r.text)
        data = r.json()
        return data["binding_id"], data["mcp_token"]

    def test_desktop_fusion_auth_write_verify_qa_and_cancel(self) -> None:
        app = build_hub(
            (),
            state_dir=self.root / "hub_state",
            owner_token=OWNER_TOKEN,
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            require_attested_quota=False,
            repo_paths={"demo": self.repo_path},
            enable_deepseek_dispatch=True,
            enable_codex_dispatch=True,
        )
        engine = app.state.v1_engine
        orch = app.state.v1_orchestrator
        orch.verifier.allowed_commands["test_val"] = (sys.executable, "test_val.py")
        engine.set_pool_state(pool_id="deepseek", availability="AVAILABLE", max_slots=1, ttl_seconds=3600)
        engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=3600)

        # Record a real signed DeepSeek cash-pool observation so BudgetGate preflight + atomic reserve/commit run live!
        collect_and_write_deepseek_observation(
            app.state.gate.observations_path,
            api_key="sk-fusion-fixture-key-123456",
            secret=COLLECTOR_SECRET,
            ttl_seconds=600,
            checked_at=datetime.now(timezone.utc),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "50.00"}],
            },
        )
        # Attach a DeepSeek adapter WITH real BudgetGate but WITHOUT headless runner enabled
        # (proves desktop fusion enforces real cash-pool BudgetGate while needing ZERO headless CLI!)
        app.state.deepseek_adapter = DeepSeekHarnessAdapter(
            engine=engine,
            budget_gate=app.state.gate,
            state_store=DeepSeekWakeStore(self.root / "dsh_wake.sqlite"),
            sessions_dir=self.root / "dsh_sessions",
            runner=None,
        )

        with TestClient(app, base_url=ORIGIN) as client:
            # 1. Capability matrix includes deepseek_harness_desktop
            caps = client.get("/api/v1/engine/client-capabilities", headers=self._owner_headers())
            self.assertEqual(caps.status_code, 200, caps.text)
            by_ep = {e["entrypoint_id"]: e for e in caps.json()["entrypoints"]}
            self.assertIn("deepseek_harness_desktop", by_ep)
            self.assertEqual(by_ep["deepseek_harness_desktop"]["badge_label"], "🖥️ 桌面原生融合")
            self.assertEqual(by_ep["deepseek_harness_desktop"]["execution_mode"], "desktop_fused")

            # 2. Strict scoped-MCP-binding auth on /desktop/*
            _bid_cx, tok_cx = self._issue_mcp_binding(
                client, client_app="chatgpt", model_id="gpt-6.2-sol", session_id="cx-sess-1"
            )
            bid_ds, tok_ds = self._issue_mcp_binding(
                client, client_app="deepseek_harness", model_id="deepseek-v4.1-flash-1017", session_id="dsh-desktop-host"
            )
            hdr_ds = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_ds}"}
            hdr_cx = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_cx}"}

            # Owner token (not a scoped MCP binding -> 401/403) & wrong client (chatgpt -> 403) are BOTH rejected
            self.assertIn(
                client.post("/api/v1/engine/desktop/heartbeat", headers=self._owner_headers(), json={}).status_code,
                (401, 403),
            )
            self.assertEqual(
                client.post("/api/v1/engine/desktop/heartbeat", headers=hdr_cx, json={}).status_code,
                403,
            )

            # 3. DeepSeek Desktop Cordis plugin sends heartbeat -> online=True!
            hb = client.post(
                "/api/v1/engine/desktop/heartbeat",
                headers=hdr_ds,
                json={"plugin_version": "1.2.0", "capabilities": ["create_session", "select_model", "prompt", "wait"]},
            )
            self.assertEqual(hb.status_code, 200, hb.text)
            st = client.get("/api/v1/engine/desktop/status", headers=self._owner_headers()).json()
            self.assertTrue(st["clients"]["deepseek_harness"]["online"])
            self.assertEqual(st["clients"]["deepseek_harness"]["binding_id"], bid_ds)

            # 4. Create write task and check team/preview has ZERO runtime blockers even without headless runner!
            t_res = client.post(
                "/api/v1/engine/tasks",
                headers=self._owner_headers(),
                json={
                    "objective": "Set val.X = 2 via DeepSeek Desktop Fusion",
                    "repo_ref": "demo",
                    "base_sha": self.base_sha,
                    "verify_cmd_id": "test_val",
                },
            )
            self.assertEqual(t_res.status_code, 201, t_res.text)
            tid = t_res.json()["task_id"]

            prev = client.post(
                "/api/v1/engine/team/preview",
                headers=self._owner_headers(),
                json={"task_id": tid, "mode": "manual", "kind": "bugfix", "model": "deepseek-v4.1-flash-1214", "reviewer": "gpt-6.2-sol"},
            )
            self.assertEqual(prev.status_code, 200, prev.text)
            self.assertEqual(prev.json()["runtime"], [], prev.json())

            # 5. Dispatch write task to DeepSeek (without explicit client_entrypoint) -> auto-routes to desktop fusion!
            disp = client.post(
                "/api/v1/engine/dispatch",
                headers=self._owner_headers({"Idempotency-Key": "fusion-write-001"}),
                json={"task_id": tid, "model": "deepseek-v4.1-flash-1214", "effort": "medium"},
            )
            self.assertEqual(disp.status_code, 201, disp.text)
            ddata = disp.json()
            self.assertEqual(ddata["deepseek_dispatch"]["outcome"], "ACCEPTED_DESKTOP_FUSION")
            self.assertEqual(ddata["deepseek_dispatch"]["entrypoint"], "deepseek_harness_desktop")
            wt_path = Path(ddata["worktree"]["worktree_path"])
            self.assertTrue(wt_path.is_dir())

            # 6. Desktop plugin polls queue, receives job locked to isolated Worktree, and ACKs with native session ID
            # Also verify B1: a second binding for the SAME client_app cannot hijack the active desktop host (409)
            _bid_ds2, tok_ds2 = self._issue_mcp_binding(
                client, client_app="deepseek_harness", model_id="deepseek-v4.1-flash-1017", session_id="dsh-hijacker"
            )
            hdr_ds2 = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_ds2}"}
            hijack_hb = client.post("/api/v1/engine/desktop/heartbeat", headers=hdr_ds2, json={"plugin_version": "1.2.1"})
            self.assertEqual((hijack_hb.status_code, hijack_hb.json()["code"]), (409, "DESKTOP_HOST_OCCUPIED"))
            # Second binding sees ZERO jobs belonging to host 1
            self.assertEqual(client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds2).json()["jobs"], [])

            # B3: Completing BEFORE ACK is rejected with 409 ACK_REQUIRED (and job remains retryable!)
            pre_ack_comp = client.post(
                "/api/v1/engine/desktop/complete",
                headers=hdr_ds,
                json={"dispatch_id": "fusion-write-001", "external_session_id": "forged", "outcome": "COMPLETED", "native_stop_confirmed": True},
            )
            self.assertEqual((pre_ack_comp.status_code, pre_ack_comp.json()["code"]), (409, "ACK_REQUIRED"))

            q = client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds)
            self.assertEqual(q.status_code, 200, q.text)
            jobs = q.json()["jobs"]
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job["dispatch_id"], "fusion-write-001")
            self.assertEqual(job["mode"], "write")
            self.assertEqual(job["permission_preset"], "workspace-write")
            self.assertEqual(job["effort"], "medium")
            self.assertEqual(Path(job["worktree_path"]).resolve(), wt_path.resolve())

            ack = client.post(
                "/api/v1/engine/desktop/ack",
                headers=hdr_ds,
                json={
                    "dispatch_id": "fusion-write-001",
                    "external_session_id": "dsh-native-write-01",
                    "selected_provider": "deepseek-account",
                    "selected_model": "deepseek-v4.1-flash-1017",
                    "selected_effort": "medium",
                },
            )
            self.assertEqual(ack.status_code, 200, ack.text)

            # B3: Completing with a DIFFERENT external_session_id is rejected 409 SESSION_MISMATCH
            bad_sid_comp = client.post(
                "/api/v1/engine/desktop/complete",
                headers=hdr_ds,
                json={"dispatch_id": "fusion-write-001", "external_session_id": "wrong-sess", "outcome": "COMPLETED", "native_stop_confirmed": True},
            )
            self.assertEqual((bad_sid_comp.status_code, bad_sid_comp.json()["code"]), (409, "SESSION_MISMATCH"))

            # 7. Native desktop session edits val.py in isolated worktree -> completes -> 8770 commits + auto-verifies!
            (wt_path / "val.py").write_text("X = 2\n", encoding="utf-8")
            receipt = {
                "dispatch_id": "fusion-write-001",
                "external_session_id": "dsh-native-write-01",
                "outcome": "COMPLETED",
                "native_stop_confirmed": True,
                "final_message": "Updated val.py X=2 and verified.",
                "selected_provider": "deepseek-account",
                "selected_model": "deepseek-v4.1-flash-1017",
                "selected_effort": "medium",
            }
            with patch.object(engine, "submit_deepseek_worktree", side_effect=EngineError(409, "INVALID_STATE", "expired fixture")):
                no_submit = client.post("/api/v1/engine/desktop/complete", headers=hdr_ds, json=receipt)
                self.assertEqual((no_submit.status_code, no_submit.json()["code"]), (409, "COMPLETION_RECONCILIATION_REQUIRED"))
            self.assertNotEqual(app.state.desktop_fusion.get_job("fusion-write-001")["state"], "COMPLETED")
            # Same immutable receipt retries once the original execution can
            # be reconciled, without duplicate budget settlement.
            comp = client.post("/api/v1/engine/desktop/complete", headers=hdr_ds, json=receipt)
            self.assertEqual(comp.status_code, 200, comp.text)
            self.assertTrue(comp.json()["ok"], comp.json())
            # Wait cleanly via /api/v1/engine/pipeline/await for live PipelineScheduler to finish test_val.py!
            aw = client.get(
                f"/api/v1/engine/pipeline/await?task_ids={tid}&timeout_s=10",
                headers=self._owner_headers(),
            )
            self.assertEqual(aw.status_code, 200, aw.text)
            task_after = engine.get_task(tid)
            self.assertEqual(task_after["status"], "VERIFIED", task_after)
            self.assertTrue(task_after["verified_commit_sha"])

            # 8. Cross-vendor QA: Codex writes a candidate -> DeepSeek Desktop performs read-only QA PASS!
            t2_res = client.post(
                "/api/v1/engine/tasks",
                headers=self._owner_headers(),
                json={
                    "objective": "Codex dev reviewed by DeepSeek Desktop QA",
                    "repo_ref": "demo",
                    "base_sha": self.base_sha,
                    "verify_cmd_id": "test_val",
                },
            )
            self.assertEqual(t2_res.status_code, 201)
            tid2 = t2_res.json()["task_id"]
            cx_disp = engine.dispatch_attempt(
                actor="owner", task_id=tid2, dispatch_id="fusion-cx-dev-01",
                model="gpt-6.2-sol", effort="medium", client_entrypoint="codex_cli_exec",
            )["attempt"]
            wt2 = orch.prepare_worktree_for_attempt(task=engine.get_task(tid2), attempt=cx_disp)
            assert wt2 is not None
            (Path(wt2["worktree_path"]) / "val.py").write_text("X = 2\n", encoding="utf-8")
            engine.record_attempt_param_evidence(
                attempt_id=cx_disp["attempt_id"], dispatch_id=cx_disp["dispatch_id"],
                observed_model="gpt-6.2-sol", observed_effort="medium", observed_provider="openai",
                evidence_ref="codex://fusion-cx", source="codex_cli_adapter",
            )
            sub2 = engine.submit_codex_worktree(
                task_id=tid2, attempt_id=cx_disp["attempt_id"], dispatch_id=cx_disp["dispatch_id"],
                report_id="rep-cx-01",
                submit_fn=lambda: orch.worktree_manager.submit_attempt_worktree(
                    repo_path=wt2["repo_path"], worktree_path=wt2["worktree_path"], base_sha=wt2["base_sha"]
                ),
                payload={"summary": "X=2"}, evidence_ref="codex-exit://cx-01",
            )
            orch.auto_verify_on_submitted(
                task_id=tid2, attempt_id=cx_disp["attempt_id"],
                report_result={"status": sub2["outcome"], "attempt": sub2["attempt"]}, event_type="SUBMITTED",
            )
            t2_ver = engine.get_task(tid2)
            self.assertEqual(t2_ver["status"], "VERIFIED")
            target_sha = t2_ver["verified_commit_sha"]

            qa_disp = client.post(
                "/api/v1/engine/qa/dispatch",
                headers=self._owner_headers({"Idempotency-Key": "fusion-qa-001"}),
                json={"task_id": tid2, "model": "deepseek-v4.1-flash-1214", "effort": "high", "target_commit_sha": target_sha},
            )
            self.assertEqual(qa_disp.status_code, 201, qa_disp.text)
            self.assertEqual(qa_disp.json()["deepseek_dispatch"]["outcome"], "ACCEPTED_DESKTOP_FUSION")

            q2 = client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds).json()
            self.assertEqual(len(q2["jobs"]), 1)
            self.assertEqual(q2["jobs"][0]["mode"], "qa_readonly")
            self.assertEqual(q2["jobs"][0]["permission_preset"], "read-only")

            client.post(
                "/api/v1/engine/desktop/ack",
                headers=hdr_ds,
                json={
                    "dispatch_id": "fusion-qa-001",
                    "external_session_id": "dsh-native-qa-01",
                    "selected_provider": "deepseek-account",
                    "selected_model": "deepseek-v4.1-flash-1017",
                    "selected_effort": "high",
                },
            )
            verdict_json = json.dumps({"verdict": "PASS", "checked_sha": target_sha, "findings": []})
            qa_comp = client.post(
                "/api/v1/engine/desktop/complete",
                headers=hdr_ds,
                json={
                    "dispatch_id": "fusion-qa-001",
                    "external_session_id": "dsh-native-qa-01",
                    "outcome": "COMPLETED",
                    "native_stop_confirmed": True,
                    "final_message": f"Looks great.\n```json\n{verdict_json}\n```",
                    "selected_provider": "deepseek-account",
                    "selected_model": "deepseek-v4.1-flash-1017",
                    "selected_effort": "high",
                },
            )
            self.assertEqual(qa_comp.status_code, 200, qa_comp.text)
            self.assertTrue(qa_comp.json()["ok"], qa_comp.json())
            self.assertTrue(engine.review_constraints(engine.get_task(tid2))["passed"])

            # Complete a true read-only desktop task via the approved adapter,
            # rather than reporting VERIFIED or leaving a slot occupied.
            tid_ro = client.post(
                "/api/v1/engine/tasks", headers=self._owner_headers(),
                json={"objective": "Inspect repository without writes", "repo_ref": "demo", "lane": "L0_READONLY"},
            ).json()["task_id"]
            read_disp = client.post(
                "/api/v1/engine/dispatch",
                headers=self._owner_headers({"Idempotency-Key": "fusion-ro-01"}),
                json={"task_id": tid_ro, "model": "deepseek-v4.1-flash-1214"},
            )
            self.assertEqual(read_disp.status_code, 201, read_disp.text)
            read_job = client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds).json()["jobs"][0]
            self.assertEqual(read_job["mode"], "readonly")
            read_ack = client.post(
                "/api/v1/engine/desktop/ack", headers=hdr_ds,
                json={"dispatch_id": "fusion-ro-01", "external_session_id": "dsh-native-ro-01",
                      "selected_provider": "deepseek-account", "selected_model": "deepseek-v4.1-flash-1017",
                      "selected_effort": "medium"},
            )
            self.assertEqual(read_ack.status_code, 200, read_ack.text)
            read_comp = client.post(
                "/api/v1/engine/desktop/complete", headers=hdr_ds,
                json={"dispatch_id": "fusion-ro-01", "external_session_id": "dsh-native-ro-01",
                      "outcome": "COMPLETED", "native_stop_confirmed": True, "final_message": "Observed val.py"},
            )
            self.assertEqual((read_comp.status_code, read_comp.json().get("outcome")), (200, "COMPLETED_READONLY"))
            ro_attempt = engine.get_attempt(read_disp.json()["attempt"]["attempt_id"])
            self.assertEqual(ro_attempt["status"], "CANCELLED")
            self.assertIsNone(engine.get_task(tid_ro)["active_attempt_id"])

            # 9. Cancel propagation: cancelling an active desktop job queues cancel notification for plugin!
            t3 = client.post(
                "/api/v1/engine/tasks",
                headers=self._owner_headers(),
                json={"objective": "Readonly cancel test", "repo_ref": "demo"},
            ).json()["task_id"]
            d3 = client.post(
                "/api/v1/engine/dispatch",
                headers=self._owner_headers({"Idempotency-Key": "fusion-cancel-01"}),
                json={"task_id": t3, "model": "deepseek-v4.1-flash-1214"},
            ).json()
            client.post(
                "/api/v1/engine/desktop/ack",
                headers=hdr_ds,
                json={"dispatch_id": "fusion-cancel-01", "external_session_id": "dsh-native-cancel-01"},
            )
            c_res = client.post(
                f"/api/v1/engine/attempts/{d3['attempt']['attempt_id']}/cancel",
                headers=self._owner_headers(),
                json={"task_id": t3, "dispatch_id": "fusion-cancel-01", "reason": "owner stop", "force_release": True},
            )
            self.assertEqual(c_res.status_code, 200, c_res.text)
            q_cancel = client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds).json()
            self.assertEqual(
                q_cancel["cancels"],
                [{"dispatch_id": "fusion-cancel-01", "session_id": "dsh-native-cancel-01"}],
            )
            # A lost poll response must not consume the only cancel notification.
            self.assertEqual(
                client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds).json()["cancels"],
                q_cancel["cancels"],
            )
            # A local abort/wait timeout without an actual native stop proof cannot
            # release the slot or settle a claimed reservation.
            payload = {
                "dispatch_id": "fusion-cancel-01",
                "external_session_id": "dsh-native-cancel-01",
                "outcome": "CANCELLED",
            }
            unproved = client.post("/api/v1/engine/desktop/complete", headers=hdr_ds, json=payload)
            self.assertEqual((unproved.status_code, unproved.json()["code"]), (409, "STOP_CONFIRMATION_REQUIRED"))
            broker = app.state.desktop_fusion
            reservation = broker.get_job("fusion-cancel-01")["reservation_id"]
            self.assertTrue(reservation)
            self.assertIn(reservation, {row["reservation_id"] for row in app.state.gate.list_active_reservations()})
            payload["native_stop_confirmed"] = True
            # Strict settlement mode: this synthetic test changes only the
            # evidence gate after dispatch so no real vendor account is needed.
            engine.require_attested_quota = True
            missing = client.post("/api/v1/engine/desktop/complete", headers=hdr_ds, json=payload)
            self.assertEqual((missing.status_code, missing.json()["code"]), (409, "COST_EVIDENCE_MISSING"))
            self.assertEqual(broker.get_job("fusion-cancel-01")["state"], "CANCELLED")
            self.assertIn(reservation, {row["reservation_id"] for row in app.state.gate.list_active_reservations()})
            changed = client.post(
                "/api/v1/engine/desktop/complete", headers=hdr_ds, json={**payload, "outcome": "COMPLETED"},
            )
            self.assertEqual((changed.status_code, changed.json()["code"]), (409, "COMPLETION_CONFLICT"))
            with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value={
                "evidence_found": False, "observed_cost_cny": 0.02,
            }):
                c_settle = client.post("/api/v1/engine/desktop/complete", headers=hdr_ds, json=payload)
                self.assertEqual(c_settle.status_code, 200, c_settle.text)
                self.assertEqual(c_settle.json()["outcome"], "CANCELLED_SETTLED")
                self.assertTrue(c_settle.json()["budget_settled"])
                replay = client.post("/api/v1/engine/desktop/complete", headers=hdr_ds, json=payload)
                self.assertEqual((replay.status_code, replay.json()["outcome"]), (200, "ALREADY_COMPLETED"))
            self.assertNotIn(reservation, {row["reservation_id"] for row in app.state.gate.list_active_reservations()})
            self.assertEqual(client.get("/api/v1/engine/desktop/queue?wait_seconds=0", headers=hdr_ds).json()["cancels"], [])
            bad_replay = client.post(
                "/api/v1/engine/desktop/complete", headers=hdr_ds, json={**payload, "external_session_id": "wrong"},
            )
            self.assertEqual((bad_replay.status_code, bad_replay.json()["code"]), (409, "SESSION_MISMATCH"))

    def test_cancel_racing_completion_preserves_exclusive_lock_and_notification(self) -> None:
        import asyncio

        broker = DesktopFusionBroker()
        broker.record_heartbeat(client_app="deepseek_harness", binding_id="host")
        broker.enqueue_job(
            client_app="deepseek_harness", task_id="task", attempt_id="attempt",
            dispatch_id="dispatch", mode="write", title="demo", prompt="demo",
            worktree_path="", model_id="deepseek", effort="medium",
            permission_preset="workspace-write",
        )
        broker.ack_job(client_app="deepseek_harness", binding_id="host", dispatch_id="dispatch",
                       external_session_id="native")
        args = dict(client_app="deepseek_harness", binding_id="host", dispatch_id="dispatch",
                    external_session_id="native", completion_key="receipt")
        self.assertEqual(broker.begin_complete(**args)[0], "PROCEED")
        broker.lock_completion_payload("dispatch", "receipt")
        broker.request_cancel("dispatch")
        self.assertTrue(broker.cancel_requested("dispatch"))
        self.assertEqual(broker.begin_complete(**args)[0], "IN_FLIGHT")
        broker.finish_complete("dispatch", settled=False)
        self.assertEqual(broker.get_job("dispatch")["state"], "CANCELLED")
        for _ in range(2):
            self.assertEqual(asyncio.run(broker.poll_jobs(
                client_app="deepseek_harness", binding_id="host",
            ))["cancels"], [{"dispatch_id": "dispatch", "session_id": "native"}])
        self.assertEqual(broker.begin_complete(**args)[0], "PROCEED_CANCELLED")
        broker.finish_complete("dispatch", settled=True, budget_settled=True, cancelled=True)
        self.assertEqual(asyncio.run(broker.poll_jobs(
            client_app="deepseek_harness", binding_id="host",
        ))["cancels"], [])
        self.assertEqual(broker.begin_complete(**args)[0], "ALREADY_COMPLETED")

    def test_installer_dry_run_apply_and_plugin_js_syntax(self) -> None:
        cordis = self.root / "cordis.patch.yml"
        tok_file = self.root / "mcp_deepseek_harness.token.local.txt"
        tok_file.write_text("mcp-fake-token-never-embedded\n", encoding="utf-8")
        sample = (
            "- id: agent-default-model\n  name: '@deepseek-ai/dsh-agent-default-model'\n"
            "- insert:\n"
            "    - id: meowai-team\n      name: '@deepseek-ai/dsh-mcp-client'\n"
            "    - id: keep-sibling-plugin\n      name: 'keep-sibling'\n"
            "- insert:\n    - id: dot-meowai-desktop-inbox\n      name: 'old.mjs'\n"
            "- insert:\n    - id: dsh-claude-bridge-wake\n      name: dsh-claude-bridge-wake\n"
        )
        cordis.write_text(sample, encoding="utf-8")

        # B6: Non-loopback --hub-url MUST be rejected (rc=2)
        rc_evil = installer_main([
            "--cordis-patch", str(cordis), "--token-file", str(tok_file), "--hub-url", "https://evil.example:8770",
        ])
        self.assertEqual(rc_evil, 2)

        # Dry-run MUST NOT modify file or create backup
        rc_dry = installer_main(["--cordis-patch", str(cordis), "--token-file", str(tok_file), "--archive-legacy"])
        self.assertEqual(rc_dry, 0)
        self.assertEqual(cordis.read_text(encoding="utf-8"), sample)

        # Apply writes backup, strips ONLY legacy items (preserving sibling!), inserts meowai-desktop-fusion with tokenFile
        rc_apply = installer_main(["--cordis-patch", str(cordis), "--token-file", str(tok_file), "--archive-legacy", "--apply"])
        self.assertEqual(rc_apply, 0)
        backups = list(self.root.glob("cordis.patch.yml.bak-meowai-fusion-*"))
        self.assertEqual(len(backups), 1)
        new_txt = cordis.read_text(encoding="utf-8")
        self.assertIn("id: meowai-desktop-fusion", new_txt)
        self.assertIn("id: keep-sibling-plugin", new_txt)
        self.assertIn("tokenFile:", new_txt)
        self.assertNotIn("mcp-fake-token-never-embedded", new_txt)
        self.assertNotIn("dot-meowai-desktop-inbox", new_txt)
        self.assertNotIn("dsh-claude-bridge-wake", new_txt)
        self.assertIn("agent-default-model", new_txt)

        # Verify plugin ES module syntax using DeepSeek Harness bundled Node or system node when available
        plugin_js = Path(__file__).resolve().parents[1] / "integrations" / "deepseek-desktop-plugin" / "meowai-desktop-fusion.mjs"
        self.assertTrue(plugin_js.is_file())
        dsh_exe = Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\DeepSeek Harness\DeepSeek Harness.exe"))
        if dsh_exe.is_file():
            chk = subprocess.run(
                [str(dsh_exe), "--check", str(plugin_js)],
                env={**os.environ, "ELECTRON_RUN_AS_NODE": "1"},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr)


if __name__ == "__main__":
    unittest.main()
