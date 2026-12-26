"""Offline recovery through the durable broker and the real desktop HTTP endpoints."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.unified import build_hub
from meowteam.v1.desktop_fusion import DesktopFusionBroker
from meowteam.v1.deepseek_adapter import DeepSeekHarnessAdapter, DeepSeekWakeStore
from meowteam.quota_center import write_signed_observations
from datetime import datetime, timezone

APP = "deepseek_harness"
ORIGIN = "http://127.0.0.1:8770"
OWNER = {"Origin": ORIGIN, "Authorization": "Bearer " + "offline-restart-fixture-" + "x" * 24}
SECRET = b"offline-fixture-only"
DESKTOP = "/api/v1/engine/desktop"


def enqueue(broker, did="dispatch-fixture", *, tid="task", aid="attempt", **overrides):
    args = dict(client_app=APP, task_id=tid, attempt_id=aid, dispatch_id=did, mode="readonly",
                title="private-title-fixture", prompt="private-prompt-fixture", worktree_path="",
                model_id="deepseek-v4.1-flash-1214", effort="medium", permission_preset="read-only")
    return broker.enqueue_job(**{**args, **overrides})


class JournalTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "private"
        self.now = 1000

    def broker(self):
        b = DesktopFusionBroker(state_dir=self.path, clock=lambda: self.now)
        self.addCleanup(b.close)
        return b

    def test_queue_is_frozen_and_host_online_requires_new_poll(self):
        first = self.broker()
        first.record_heartbeat(client_app=APP, binding_id="owner-binding", active_sessions=["private-active-session"])
        enqueue(first, claim_receipt="fixture-release-receipt")
        self.assertEqual(len(asyncio.run(first.poll_jobs(client_app=APP, binding_id="owner-binding"))["jobs"]), 1)
        with self.assertRaises(TimeoutError):
            self.broker()
        first.close()
        after = self.broker()
        self.assertFalse(after.is_online(APP))
        self.assertFalse(after.record_heartbeat(client_app=APP, binding_id="other-binding")[0])
        self.assertEqual(asyncio.run(after.poll_jobs(client_app=APP, binding_id="owner-binding"))["jobs"], [])
        self.assertEqual(after.ack_job(client_app=APP, binding_id="owner-binding",
                                      dispatch_id="dispatch-fixture", external_session_id="fresh-session")[0], "CONFLICT")
        self.assertEqual(after.get_job("dispatch-fixture")["state"], "RECOVERING")
        self.assertNotIn("prompt", after.get_job("dispatch-fixture"))
        with closing(sqlite3.connect(self.path / "desktop.sqlite3")) as conn:
            stored = str(conn.execute("SELECT receipt FROM jobs").fetchall()) + str(conn.execute("SELECT lease FROM hosts").fetchall())
        self.assertNotIn("private-title-fixture", stored)
        self.assertNotIn("private-prompt-fixture", stored)
        self.assertNotIn("private-active-session", stored)

    def test_stale_host_cannot_start_new_jobs_after_binding_takeover(self):
        broker = self.broker()
        broker.record_heartbeat(client_app=APP, binding_id="original")
        enqueue(broker, did="ack-known")
        enqueue(broker, did="not-started")
        ack = dict(client_app=APP, binding_id="original", dispatch_id="ack-known",
                   external_session_id="previous-session", selected_provider="provider",
                   selected_model="model", selected_effort="medium")
        self.assertEqual(broker.ack_job(**ack)[0],"OK")
        self.now += 60
        self.assertTrue(broker.record_heartbeat(client_app=APP,binding_id="replacement")[0])
        old_poll = asyncio.run(broker.poll_jobs(client_app=APP,binding_id="original"))
        self.assertEqual(old_poll["jobs"],[])
        self.assertEqual(broker.ack_job(**{**ack,"dispatch_id":"not-started","external_session_id":"fresh"})[0],"CONFLICT")
        # An old binding may still reconcile a known original execution.
        self.assertEqual(broker.recover_ack(**ack)[0],"IDEMPOTENT")

    def test_interrupted_completion_retry_and_cancel_survive_restart(self):
        b = self.broker()
        b.record_heartbeat(client_app=APP, binding_id="owner-binding")
        enqueue(b, claim_receipt="fixture-release-receipt")
        args = dict(client_app=APP, binding_id="owner-binding", dispatch_id="dispatch-fixture",
                    external_session_id="original-native")
        self.assertEqual(b.ack_job(**args)[0], "OK")
        self.assertEqual(b.get_job(args["dispatch_id"])["claim_receipt"], "")
        original = {**args, "completion_key": "f"*64}
        self.assertEqual(b.begin_complete(**original)[0], "PROCEED")
        b.lock_completion_payload(args["dispatch_id"], original["completion_key"])
        b.request_cancel(args["dispatch_id"])
        b.close()  # process died after receipt lock, before finish
        b = self.broker()
        self.assertEqual(b.get_job(args["dispatch_id"])["state"], "CANCELLED")
        self.assertEqual(b.begin_complete(**{**original, "binding_id": "other"})[0], "NOT_FOUND")
        self.assertEqual(b.begin_complete(**{**original, "completion_key": "a"*64})[0], "COMPLETION_CONFLICT")
        self.assertEqual(b.begin_complete(**{**original, "external_session_id": "different"})[0], "SESSION_MISMATCH")
        self.assertEqual(asyncio.run(b.poll_jobs(client_app=APP, binding_id="owner-binding"))["cancels"],
                         [{"dispatch_id":args["dispatch_id"],"session_id":"original-native"}])
        self.assertEqual(b.begin_complete(**original)[0], "PROCEED_CANCELLED")
        b.finish_complete(args["dispatch_id"], settled=True, budget_settled=True, cancelled=True)
        b.close()
        b = self.broker()
        self.assertEqual(b.begin_complete(**original)[0], "ALREADY_COMPLETED")
        self.assertTrue(b.get_job(args["dispatch_id"])["budget_settled"])
        self.assertEqual(asyncio.run(b.poll_jobs(client_app=APP, binding_id="owner-binding"))["cancels"], [])

    def test_process_death_releases_journal_lock_and_retains_frozen_receipt(self):
        code = """
import os, sys
from pathlib import Path
from meowteam.v1.desktop_fusion import DesktopFusionBroker
APP = "deepseek_harness"
broker = DesktopFusionBroker(state_dir=Path(sys.argv[1]), clock=lambda: 1000)
broker.record_heartbeat(client_app=APP, binding_id="owner-binding")
broker.enqueue_job(client_app=APP, task_id="task", attempt_id="attempt", dispatch_id="dispatch-fixture",
                   mode="readonly", title="demo", prompt="demo", worktree_path="", model_id="deepseek",
                   effort="medium", permission_preset="read-only")
args = dict(client_app=APP, binding_id="owner-binding", dispatch_id="dispatch-fixture",
            external_session_id="original-native")
assert broker.ack_job(**args)[0] == "OK"
assert broker.begin_complete(**args, completion_key="f"*64)[0] == "PROCEED"
broker.lock_completion_payload("dispatch-fixture", "f"*64)
# Exit without close/finally or interpreter finalizers.
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", code, str(self.path)],
                       check=True, timeout=15)
        b = self.broker()
        self.assertEqual(b.get_job("dispatch-fixture")["state"],"ACKED")
        original = dict(client_app=APP, binding_id="owner-binding", dispatch_id="dispatch-fixture",
                        external_session_id="original-native", completion_key="f"*64)
        self.assertEqual(b.begin_complete(**{**original,"completion_key":"b"*64})[0],"COMPLETION_CONFLICT")
        self.assertEqual(b.begin_complete(**original)[0],"PROCEED")

    def test_failed_journal_write_cannot_admit_ack(self):
        b = self.broker()
        b.record_heartbeat(client_app=APP, binding_id="owner-binding")
        enqueue(b)
        with patch.object(b._journal, "save_job", side_effect=sqlite3.OperationalError("fixture write failure")):
            with self.assertRaises(sqlite3.OperationalError):
                b.ack_job(client_app=APP, binding_id="owner-binding", dispatch_id="dispatch-fixture",
                          external_session_id="native")
        self.assertEqual(b.get_job("dispatch-fixture")["state"], "QUEUED")


class DesktopHTTPRestartTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def client(self):
        app = build_hub((), state_dir=self.root / "hub", owner_token=OWNER["Authorization"].split()[1],
                        require_default_leader=False, collector_secret=SECRET, enable_deepseek_dispatch=True,
                        require_attested_quota=False)
        adapter = DeepSeekHarnessAdapter(engine=app.state.v1_engine, budget_gate=app.state.gate,
                                         state_store=DeepSeekWakeStore(self.root / "wake.sqlite"),
                                         sessions_dir=self.root / "native-evidence", runner=None)
        app.state.deepseek_adapter = adapter
        return TestClient(app, base_url=ORIGIN)

    def native_binding(self, client):
        r = client.post("/api/v1/cockpit/mcp/bindings", headers=OWNER,
                        json={"client_app": APP, "model_id": "deepseek-v4.1-flash-1017", "session_id": "native-binding"})
        self.assertEqual(r.status_code, 201, r.text)
        return {"Origin": ORIGIN, "Authorization": "Bearer " + r.json()["mcp_token"]}

    def dispatch(self, client, headers, key):
        app = client.app
        app.state.v1_engine.set_pool_state(pool_id="deepseek", availability="AVAILABLE", max_slots=3, ttl_seconds=600)
        write_signed_observations(app.state.gate.observations_path, {"deepseek": {
            "pool_id":"deepseek", "provider":"deepseek_api", "client_app":"deepseek_harness",
            "account_ref":"fixture", "source":"collector:deepseek_wallet", "balance_cny":10,
            "checked_at":datetime.now(timezone.utc).isoformat(), "is_available":True}}, SECRET)
        self.assertEqual(client.post(DESKTOP+"/heartbeat", headers=headers, json={}).status_code, 200)
        task = client.post("/api/v1/engine/tasks", headers=OWNER, json={"objective":"offline read-only fixture"}).json()
        self.assertIn("task_id", task, task)
        result = client.post("/api/v1/engine/dispatch", headers={**OWNER,"Idempotency-Key":key},
                             json={"task_id":task["task_id"], "model":"deepseek-v4.1-flash-1214", "effort":"medium", "workspace_path":str(self.root)})
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json()["deepseek_dispatch"]["outcome"], "ACCEPTED_DESKTOP_FUSION")
        return client.app.state.desktop_fusion.get_job(key)

    def test_ack_recovery_is_read_only_and_prompt_acceptance_is_not_running(self):
        key = "receipt-protocol-1"
        receipt = {"dispatch_id":key, "external_session_id":"native-receipt",
                   "selected_model":"deepseek-v4.1-flash-1214","selected_effort":"medium",
                   "selected_provider":"deepseek-account"}
        accepted = {k: receipt[k] for k in ("dispatch_id", "external_session_id")}
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
            pending = client.post(DESKTOP+"/ack",headers=headers,json={**receipt,"recovery_only":True})
            self.assertEqual((pending.status_code,pending.json()["code"]),(409,"ACK_NOT_BOUND"))
            too_early = client.post(DESKTOP+"/accepted",headers=headers,json=accepted)
            self.assertEqual(too_early.status_code,409)
            ack = client.post(DESKTOP+"/ack",headers=headers,json=receipt)
            self.assertEqual((ack.status_code,ack.json()["status"],ack.json()["launch_allowed"]),(200,"OK",True))
            engine = client.app.state.v1_engine
            self.assertEqual(engine.get_attempt(job["attempt_id"])["status"],"DISPATCHING")
            changed = client.post(DESKTOP+"/ack",headers=headers,json={**receipt,"selected_effort":"high","recovery_only":True})
            self.assertEqual((changed.status_code,changed.json()["code"]),(409,"ACK_CONFLICT"))
            duplicate = client.post(DESKTOP+"/ack",headers=headers,json=receipt)
            self.assertEqual((duplicate.status_code,duplicate.json()["code"],duplicate.json()["status"],duplicate.json()["launch_allowed"]),(409,"ACK_REPLAY_ONLY","IDEMPOTENT",False))
            wrong = client.post(DESKTOP+"/accepted",headers=headers,json={**accepted,"external_session_id":"different"})
            self.assertEqual(wrong.status_code,409)
            for expected in ("RECORDED","DUPLICATE"):
                result = client.post(DESKTOP+"/accepted",headers=headers,json=accepted)
                self.assertEqual((result.status_code,result.json()["status"]),(200,expected))
            self.assertEqual(engine.get_attempt(job["attempt_id"])["status"],"DISPATCHING")
            events = engine.list_events(task_id=job["task_id"])
            self.assertEqual(sum(r["event_type"]=="attempt.desktop_session_bound" for r in events),1)
            self.assertEqual(sum(r["event_type"]=="attempt.desktop_prompt_accepted" for r in events),1)
            engine.request_cancel(actor="owner", task_id=job["task_id"], attempt_id=job["attempt_id"],
                                  dispatch_id=key, reason="receipt fixture")
        with self.client() as client:
            recovered = client.post(DESKTOP+"/ack",headers=headers,json={**receipt,"recovery_only":True})
            self.assertEqual((recovered.status_code,recovered.json()["status"],recovered.json()["launch_allowed"]),
                             (200,"IDEMPOTENT",False))
            forbidden = client.post(DESKTOP+"/ack",headers=headers,json=receipt)
            self.assertEqual(forbidden.status_code,409)

    def test_overview_keeps_pending_cancel_after_recent_events_roll_over(self):
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, "cancel-window-fixture")
            engine = client.app.state.v1_engine
            engine.request_cancel(actor="owner",task_id=job["task_id"],attempt_id=job["attempt_id"],
                                  dispatch_id=job["dispatch_id"],reason="keep slot")
            # The overview returns the latest 60 events; the projection must
            # still report the authoritative cancellation flag after eviction.
            with engine._tx() as conn:
                for i in range(65):
                    engine._append_event(conn,event_type="fixture.noise",source="fixture",payload_summary={"seq":i})
            response = client.get("/api/v1/engine/overview",headers=OWNER)
            self.assertEqual(response.status_code,200,response.text)
            data = response.json()
            self.assertFalse(any(e["event_type"]=="attempt.cancel_requested" for e in data["events"]))
            task = next(t for t in data["tasks"] if t["task_id"]==job["task_id"])
            slot = next(a for a in data["occupied_slots"] if a["attempt_id"]==job["attempt_id"])
            self.assertTrue(task["last_cancel_requested"])
            self.assertTrue(slot["cancel_requested"])

    def test_ack_does_not_authorize_terminal_transition(self):
        key = "state-race-fixture"
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
            engine = client.app.state.v1_engine
            original = engine.record_desktop_session_receipt
            def terminal_after_bound(**kw):
                result = original(**kw)
                engine.fail_attempt(attempt_id=job["attempt_id"], dispatch_id=key, reason="synthetic terminal callback")
                return result
            with patch.object(engine, "record_desktop_session_receipt", side_effect=terminal_after_bound):
                reply = client.post(DESKTOP+"/ack", headers=headers, json={
                    "dispatch_id":key, "external_session_id":"native-race",
                    "selected_model":"deepseek-v4.1-flash-1017", "selected_effort":"medium",
                    "selected_provider":"deepseek-account",
                })
            self.assertEqual((reply.status_code, reply.json()["launch_allowed"]),(409,False))
            self.assertEqual(engine.get_attempt(job["attempt_id"])["status"],"FAILED")

    def test_crash_between_broker_ack_and_engine_event_is_recoverable_without_launch(self):
        key = "receipt-protocol-2"
        receipt = {"dispatch_id":key, "external_session_id":"native-receipt",
                   "selected_model":"deepseek-v4.1-flash-1214","selected_effort":"medium",
                   "selected_provider":"deepseek-account"}
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
            engine = client.app.state.v1_engine
            # A broker ACK was persisted but the application died before its
            # audit record and before sending the HTTP response.
            with patch.object(engine, "record_desktop_session_receipt", side_effect=RuntimeError("fixture crash")):
                with self.assertRaises(RuntimeError):
                    client.post(DESKTOP+"/ack",headers=headers,json=receipt)
            self.assertEqual(client.app.state.desktop_fusion.get_job(key)["state"],"ACKED")
        with self.client() as client:
            recovered = client.post(DESKTOP+"/ack",headers=headers,json={**receipt,"recovery_only":True})
            self.assertEqual((recovered.status_code,recovered.json()["status"],recovered.json()["launch_allowed"]),
                             (200,"IDEMPOTENT",False))
            events = client.app.state.v1_engine.list_events(task_id=job["task_id"])
            self.assertEqual(sum(r["event_type"]=="attempt.desktop_session_bound" for r in events),1)

    def test_http_ack_and_cancel_receipts_resume_with_no_relaunch(self):
        key = "restart-desktop-001"
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
            ack = client.post(DESKTOP+"/ack",headers=headers,json={
                "dispatch_id":key,"external_session_id":"native-restart",
                "selected_model":"deepseek-v4.1-flash-1214","selected_effort":"medium","selected_provider":"deepseek-account"})
            self.assertEqual(ack.status_code, 200, ack.text)
            # Engine flags cancellation first; simulate crash in the gap
            # before the HTTP cancel path can write it to the desktop broker.
            client.app.state.v1_engine.request_cancel(actor="owner", task_id=job["task_id"],
                attempt_id=job["attempt_id"], dispatch_id=key, reason="offline fixture")
        with self.client() as client:
            q = client.get(DESKTOP+"/queue",headers=headers).json()
            self.assertEqual(q, {"jobs":[], "cancels":[{"dispatch_id":key,"session_id":"native-restart"}]})
            receipt = {"dispatch_id":key, "external_session_id":"native-restart",
                       "outcome":"CANCELLED", "native_stop_confirmed":True}
            # The only expense evidence is a synthetic local-session parser
            # stub. No native desktop, actual wallet, or external API called.
            with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence",
                       return_value={"evidence_found":False,"observed_cost_cny":0.01}):
                r = client.post(DESKTOP+"/complete",headers=headers,json=receipt)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["outcome"], "CANCELLED_SETTLED")
            self.assertEqual(client.app.state.gate.list_active_reservations(), [])
        with self.client() as client:
            replay = client.post(DESKTOP+"/complete",headers=headers,json=receipt)
            self.assertEqual(replay.json()["outcome"],"ALREADY_COMPLETED")
            self.assertEqual(client.get(DESKTOP+"/queue",headers=headers).json(), {"jobs":[],"cancels":[]})
            self.assertAlmostEqual(client.app.state.gate.budget_view()["pools"]["deepseek"]["actual_committed"],0.01)

    def test_http_failed_receipt_retry_after_crash_between_budget_commit_and_broker_finish(self):
        self._assert_receipt_retry_after_crash("FAILED", "FAILED")

    def test_http_success_receipt_retry_after_crash_between_budget_commit_and_broker_finish(self):
        self._assert_receipt_retry_after_crash("COMPLETED", "COMPLETED_READONLY")

    def _assert_receipt_retry_after_crash(self, native_outcome, expected_outcome):
        key = "restart-desktop-003"
        receipt = {"dispatch_id":key, "external_session_id":"native-restart-3", "outcome":native_outcome,
                   "native_stop_confirmed":True, "final_message":"offline done"}
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
            self.assertEqual(job["mode"], "readonly")
            ack = client.post(DESKTOP+"/ack",headers=headers,json={
                "dispatch_id":key,"external_session_id":receipt["external_session_id"],
                "selected_model":"deepseek-v4.1-flash-1017","selected_effort":"medium"})
            self.assertEqual(ack.status_code,200,ack.text)
            # Run the actual completion, crash the journal final transition
            # after budget settlement and engine report have already committed.
            broker = client.app.state.desktop_fusion
            with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence",
                       return_value={"evidence_found":False,"observed_cost_cny":0.01}), patch.object(
                       broker, "finish_complete", side_effect=RuntimeError("simulated process death")):
                with self.assertRaises(RuntimeError):
                    client.post(DESKTOP+"/complete",headers=headers,json=receipt)
            self.assertEqual(broker.get_job(key)["state"],"COMPLETING")
            self.assertAlmostEqual(client.app.state.gate.budget_view()["pools"]["deepseek"]["actual_committed"],0.01)
        with self.client() as client:
            self.assertEqual(client.app.state.desktop_fusion.get_job(key)["state"],"ACKED")
            changed = client.post(DESKTOP+"/complete",headers=headers,json={**receipt,"final_message":"different"})
            self.assertEqual((changed.status_code,changed.json()["code"]),(409,"COMPLETION_CONFLICT"))
            with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence",
                       return_value={"evidence_found":False,"observed_cost_cny":0.01}):
                result = client.post(DESKTOP+"/complete",headers=headers,json=receipt)
                self.assertEqual(result.status_code,200,result.text)
                self.assertEqual(result.json()["outcome"],expected_outcome)
            self.assertAlmostEqual(client.app.state.gate.budget_view()["pools"]["deepseek"]["actual_committed"],0.01)
            self.assertEqual(client.app.state.desktop_fusion.get_job(key)["state"],"COMPLETED")

    def test_verified_unstarted_release_after_restart_clears_explicit_stop_request(self):
        key = "desktop-no-start-restart"
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
        with self.client() as client:
            old_ack = client.post(DESKTOP+"/ack",headers=headers,json={
                "dispatch_id":key,"external_session_id":"not-started","recovery_only":True})
            self.assertEqual((old_ack.status_code,old_ack.json()["code"]),(409,"ACK_NOT_BOUND"))
            cancel = client.post(f"/api/v1/engine/attempts/{job['attempt_id']}/cancel",headers=OWNER,
                json={"task_id":job["task_id"],"dispatch_id":key,"reason":"stop and release","force_release":True})
            self.assertEqual(cancel.status_code,200,cancel.text)
            stopped = client.post(DESKTOP+"/complete",headers=headers,json={
                "dispatch_id":key,"external_session_id":"not-started","outcome":"FAILED_NOT_STARTED"})
            self.assertEqual((stopped.status_code,stopped.json()["outcome"]),(200,"CANCELLED_SETTLED"))
            self.assertTrue(stopped.json()["budget_settled"])
            self.assertEqual(client.app.state.gate.list_active_reservations(),[])
            engine = client.app.state.v1_engine
            self.assertEqual(engine.get_attempt(job["attempt_id"])["status"],"CANCELLED")
            self.assertIsNone(engine.get_task(job["task_id"])["active_attempt_id"])

    def test_restart_unacknowledged_dispatch_preserves_reservation_and_no_new_ack(self):
        key = "restart-desktop-002"
        with self.client() as client:
            headers = self.native_binding(client)
            job = self.dispatch(client, headers, key)
            q = client.get(DESKTOP+"/queue",headers=headers).json()
            self.assertEqual(len(q["jobs"]), 1)
        with self.client() as client:
            self.assertEqual(client.get(DESKTOP+"/queue",headers=headers).json()["jobs"], [])
            self.assertEqual(client.app.state.v1_engine.get_attempt(job["attempt_id"])["status"], "RECONCILING")
            self.assertEqual(len(client.app.state.gate.list_active_reservations()), 1)
            ack = client.post(DESKTOP+"/ack",headers=headers,json={
                "dispatch_id":key,"external_session_id":"new-native"})
            self.assertEqual(ack.status_code,409,ack.text)
            self.assertEqual(len(client.app.state.gate.list_active_reservations()), 1)
