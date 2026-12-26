"""S1-02 tests: 8766 Neon L2+ session binding, dispatch/status/cancel/report, and fail-closed v1_accept.py."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.v1 import V1ControlEngine


class FakeAgentApi:
    """In-memory stub simulating Antigravity agentapi CLI for unit testing."""

    def __init__(self, *, metadata: dict | None = None) -> None:
        self.metadata = metadata or {
            "rootConversationId": "conv-neon-live-001",
            "interactionMode": "INTERACTION_MODE_INTERACTIVE",
            "workspaceUris": ["file:///workspace"],
            "verifiedModel": "gemini-4-neon-high", "verifiedEffort": "high",
        }
        self.sent_messages: list[dict] = []

        self.grants = {}  # Only this injected, offline host sees credentials.

    def deliver_report_grant(self, *, token, attempt_id, **binding):
        if attempt_id in self.grants:
            raise AssertionError("duplicate private delivery")
        self.grants[attempt_id] = token
        return True

    def get_conversation_metadata(self, conversation_id: str) -> dict:
        if conversation_id == "missing-conv":
            from meowteam.v1.engine import EngineError
            raise EngineError(503, "UNAVAILABLE", "conversation not found")
        return {**self.metadata, "rootConversationId": conversation_id}

    def send_message(self, conversation_id: str, content: str, *, title: str = "", as_user: bool = True) -> dict:
        self.sent_messages.append({"conversation_id": conversation_id, "title": title, "as_user": as_user, "content": content})
        return {"ok": True}


class S102NeonBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = V1ControlEngine(self.root / "v1.sqlite3")
        self.addCleanup(self.engine.close)
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        self.agentapi = FakeAgentApi()
        self.app = build_app(
            self.root / "bridge8766",
            Config(mode="bridge"),
            port=8766,
            v1_engine=self.engine,
            agentapi_client=self.agentapi,
        )
        cm = TestClient(self.app, base_url="http://127.0.0.1:8766")
        self.client = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.tokens = self.app.state.tokens

    def _auth(self, role: str = "leader") -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[role]}", "Origin": "http://127.0.0.1:8766"}

    def test_l3_session_bind_dispatch_idempotency_status_and_report_dedup(self) -> None:
        # 1. Reject non-Neon model on Stage-1 bridge
        bad_bind = self.client.post(
            "/api/v1/bridge/sessions/bind",
            json={"conversation_id": "conv-1", "requested_model": "claude-sonnet-5.5"},
            headers=self._auth("leader"),
        )
        self.assertEqual(bad_bind.status_code, 403)
        self.assertEqual(bad_bind.json()["code"], "UNSUPPORTED")

        # 2. A verified session is still not a controller-side report grant.
        bind = self.client.post(
            "/api/v1/bridge/sessions/bind",
            json={"conversation_id": "conv-neon-live-001", "requested_model": "gemini-neon", "requested_effort": "high"},
            headers=self._auth("leader"),
        )
        self.assertEqual(bind.status_code, 201, bind.text)
        bdata = bind.json()
        self.assertEqual(bdata["trust_level"], "L3")
        self.assertEqual(bdata["verified_model"], "gemini-neon")
        self.assertNotIn("session_token", bdata)
        self.assertIn("agentapi:get-conversation-metadata", bdata["verification_basis"])

        # 3. Create task + engine dispatch, then push via 8766 bridge
        task = self.engine.create_task(actor="owner", objective="S1-02 live bridge flow", verify_cmd_id="test_resource_filters")
        att = self.engine.dispatch_attempt(actor="owner", task_id=task["task_id"], dispatch_id="disp-8766-01")["attempt"]
        # Scheduler allocation is not a client-side start acknowledgement.
        status_url = f"/api/v1/bridge/status?dispatch_id={att['dispatch_id']}"
        pending = self.client.get(status_url, headers=self._auth("leader"))
        self.assertEqual(pending.status_code, 200, pending.text)
        self.assertEqual(pending.json()["status"], "UNKNOWN")
        self.assertIn(pending.json()["engine_attempt_status"], ("QUEUED", "DISPATCHING"))
        dispatch_body = {
            "task_id": task["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "objective": task["objective"],
            "workspace_ref": "",
            "base_sha": "",
            "model": "gemini-neon",
            "effort": "high",
            "session_id": bdata["session_id"],
        }
        d1 = self.client.post("/api/v1/bridge/dispatch", json=dispatch_body, headers=self._auth("leader"))
        self.assertEqual(d1.status_code, 201, d1.text)
        self.assertEqual(d1.json()["status"], "ACCEPTED")
        self.assertEqual(len(self.agentapi.sent_messages), 1)

        # agentapi accepted the delivery, but the client has not reported progress yet.
        delivered = self.client.get(status_url, headers=self._auth("leader"))
        self.assertEqual(delivered.json()["status"], "UNKNOWN")
        self.assertIsNone(delivered.json()["last_report_id"])

        # Idempotent replay returns ALREADY_ACCEPTED and does NOT wake Antigravity twice
        d2 = self.client.post("/api/v1/bridge/dispatch", json=dispatch_body, headers=self._auth("leader"))
        self.assertEqual(d2.status_code, 200)
        self.assertEqual(d2.json()["status"], "ALREADY_ACCEPTED")
        self.assertEqual(len(self.agentapi.sent_messages), 1)

        # Payload conflict on same dispatch_id -> 409 IDEMPOTENCY_CONFLICT
        d_conflict = self.client.post(
            "/api/v1/bridge/dispatch",
            json={**dispatch_body, "objective": "different objective"},
            headers=self._auth("leader"),
        )
        self.assertEqual(d_conflict.status_code, 409)
        self.assertEqual(d_conflict.json()["code"], "IDEMPOTENCY_CONFLICT")

        # 4. Report requires valid short-lived X-Session-Token
        report_body = {
            "task_id": task["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "report_id": "rep-neon-001",
            "session_id": bdata["session_id"],
            "event_type": "SUBMITTED",
            "commit_sha": "1234567890abcdef1234567890abcdef12345678",
            "payload": {"summary": "done"},
        }
        # Wrong session token -> 401
        r_bad = self.client.post(
            "/api/v1/bridge/report",
            json=report_body,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": "wrong-token"},
        )
        self.assertEqual(r_bad.status_code, 401)

        # Client trying to report VERIFIED -> 403 FORBIDDEN_ROLE_TRANSITION
        r_forbid = self.client.post(
            "/api/v1/bridge/report",
            json={**report_body, "report_id": "rep-forbid", "event_type": "VERIFIED"},
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": self.agentapi.grants[att["attempt_id"]]},
        )
        self.assertEqual(r_forbid.status_code, 403)
        self.assertEqual(r_forbid.json()["code"], "FORBIDDEN_ROLE_TRANSITION")

        progress = self.client.post(
            "/api/v1/bridge/report",
            json={**report_body, "report_id": "progress-neon-001", "event_type": "PROGRESS"},
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": self.agentapi.grants[att["attempt_id"]]},
        )
        self.assertEqual(progress.status_code, 200, progress.text)
        running = self.client.get(status_url, headers=self._auth("leader")).json()
        self.assertEqual((running["status"], running["last_report_id"]), ("RUNNING", "progress-neon-001"))

        # Valid SUBMITTED -> RECORDED, replay -> DUPLICATE
        r1 = self.client.post(
            "/api/v1/bridge/report",
            json=report_body,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": self.agentapi.grants[att["attempt_id"]]},
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()["status"], "RECORDED")

        r2 = self.client.post(
            "/api/v1/bridge/report",
            json=report_body,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": self.agentapi.grants[att["attempt_id"]]},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "DUPLICATE")

        # 5. Status query by original dispatch_id returns SUBMITTED + replayable report reference
        st = self.client.get(
            f"/api/v1/bridge/status?dispatch_id={att['dispatch_id']}&task_id={task['task_id']}&attempt_id={att['attempt_id']}",
            headers=self._auth("leader"),
        )
        self.assertEqual(st.status_code, 200, st.text)
        sdata = st.json()
        self.assertEqual(sdata["status"], "SUBMITTED")
        self.assertEqual(sdata["last_report_id"], "rep-neon-001")
        self.assertEqual(sdata["commit_sha"], "1234567890abcdef1234567890abcdef12345678")

    def _dispatch_fixture(self):
        body = self.client.post("/api/v1/bridge/sessions/bind",
                                json={"conversation_id": "conv-lifecycle"}, headers=self._auth()).json()
        task = self.engine.create_task(actor="owner", objective="bridge lifecycle fixture")
        att = self.engine.dispatch_attempt(actor="owner", task_id=task["task_id"],
                                           dispatch_id="lifecycle-dispatch")["attempt"]
        return dict(task_id=task["task_id"], attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                    session_id=body["session_id"], objective=task["objective"], workspace_ref="", base_sha="",
                    model="gemini-neon", effort="high")

    def _post_dispatch(self, body):
        return self.client.post("/api/v1/bridge/dispatch", json=body, headers=self._auth())

    def _restart_adapter(self):
        from meowteam.v1.neon_bridge import NeonBridgeAdapter
        restarted = V1ControlEngine(self.root / "v1.sqlite3")
        self.addCleanup(restarted.close)
        self.app.state.neon_bridge = NeonBridgeAdapter(restarted, agentapi=self.agentapi)

    def test_receipt_replay_survives_restart_without_live_metadata(self):
        from unittest.mock import patch
        body = self._dispatch_fixture()
        accepted = self._post_dispatch(body)
        self.assertEqual(accepted.status_code, 201, accepted.text)
        self._restart_adapter()
        with patch.object(self.agentapi, "get_conversation_metadata", side_effect=OSError("client closed")):
            duplicate = self._post_dispatch(body)
            self.assertEqual(duplicate.status_code, 200, duplicate.text)
            self.assertEqual(duplicate.json(), {**accepted.json(), "status": "ALREADY_ACCEPTED"})
            changed = self._post_dispatch({**body, "objective": "edited"})
            self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(len(self.agentapi.sent_messages), 1)

    def test_lost_ack_remains_uncertain_on_retry_and_restart(self):
        from unittest.mock import patch
        body = self._dispatch_fixture()
        original = self.agentapi.send_message
        def lost_ack(*args, **kwargs):
            original(*args, **kwargs)
            raise TimeoutError("delivery receipt lost")
        with patch.object(self.agentapi, "send_message", side_effect=lost_ack):
            first = self._post_dispatch(body)
            self.assertEqual(first.status_code, 503, first.text)
            self.assertEqual(first.json()["code"], "DISPATCH_UNCERTAIN")
            self._restart_adapter()
            retry = self._post_dispatch(body)
            self.assertEqual(retry.status_code, 503, retry.text)
            self.assertEqual(retry.json()["code"], "DISPATCH_UNCERTAIN")
        self.assertEqual(len(self.agentapi.sent_messages), 1)
        self.assertEqual(self.engine.get_attempt(body["attempt_id"])["status"], "RECONCILING")

    def test_post_delivery_journal_failure_never_resends_unconfirmed_request(self):
        import sqlite3
        from unittest.mock import patch
        body = self._dispatch_fixture()
        append = self.engine._append_event
        def fail_receipt(conn, **kwargs):
            if kwargs["event_type"] == "bridge.delivery_ack":
                raise sqlite3.OperationalError("fixture disk write failed")
            return append(conn, **kwargs)
        with patch.object(self.engine, "_append_event", side_effect=fail_receipt):
            first = self._post_dispatch(body)
        self.assertEqual(first.status_code, 503, first.text)
        self.assertEqual(first.json()["code"], "DISPATCH_UNCERTAIN")
        self._restart_adapter()
        retried = self._post_dispatch(body)
        self.assertEqual(retried.status_code, 503, retried.text)
        self.assertEqual(retried.json()["code"], "DISPATCH_UNCERTAIN")
        self.assertEqual(len(self.agentapi.sent_messages), 1)

    def test_inflight_dispatch_replay_does_not_duplicate_or_change_live_attempt(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from unittest.mock import patch
        body = self._dispatch_fixture()
        entered, release = threading.Event(), threading.Event()
        original = self.agentapi.send_message
        def slow_ack(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("offline test did not release send barrier")
            return original(*args, **kwargs)
        with patch.object(self.agentapi, "send_message", side_effect=slow_ack):
            with ThreadPoolExecutor(max_workers=1) as worker:
                first = worker.submit(self._post_dispatch, body)
                try:
                    self.assertTrue(entered.wait(5))
                    duplicate = self._post_dispatch(body)
                    self.assertEqual(duplicate.status_code, 503, duplicate.text)
                    self.assertEqual(duplicate.json()["code"], "DISPATCH_UNCERTAIN")
                    self.assertEqual(self.engine.get_attempt(body["attempt_id"])["status"], "RUNNING")
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5).status_code, 201)
        self.assertEqual(self._post_dispatch(body).status_code, 200)
        self.assertEqual(len(self.agentapi.sent_messages), 1)

    def test_recheck_live_model_before_first_delivery(self):
        body = self._dispatch_fixture()
        for update in [
            {"verifiedModel": "gemini-4-hydrogen-high", "verifiedEffort": "high"},
            {"verifiedModel": "gemini-4-neon-medium", "verifiedEffort": "medium"},
            {"verifiedModel": None, "verifiedEffort": None},
        ]:
            with self.subTest(update=update):
                self.agentapi.metadata.update(update)
                failed = self._post_dispatch(body)
                self.assertEqual(failed.status_code, 403, failed.text)
                self.assertEqual(failed.json()["code"], "SESSION_MISMATCH")
                self.assertEqual(self.agentapi.grants, {})
                self.assertEqual(self.agentapi.sent_messages, [])
        self.agentapi.metadata.update(verifiedModel="gemini-4-neon-high", verifiedEffort="high")
        fixed = self._post_dispatch(body)
        self.assertEqual(fixed.status_code, 201, fixed.text)
        self.assertEqual(len(self.agentapi.sent_messages), 1)

    def test_metadata_hint_without_private_writer_never_launches(self):
        task = self.engine.create_task(actor="owner", objective="offline")
        att = self.engine.dispatch_attempt(actor="owner", task_id=task["task_id"], dispatch_id="private-001")["attempt"]
        for l3 in (False, True):
            if not l3:
                self.agentapi.metadata = {"interactionMode": "INTERACTIVE"}
            else:
                self.agentapi.metadata.update(verifiedModel="gemini-4-neon-high", verifiedEffort="high")
                self.agentapi.deliver_report_grant = None
            bind = self.client.post("/api/v1/bridge/sessions/bind", headers=self._auth(),
                                    json={"conversation_id": "conv-no-grant"}).json()
            self.assertEqual(bind["trust_level"], "L3" if l3 else "L2")
            self.assertNotIn("session_token", bind)
            res = self.client.post("/api/v1/bridge/dispatch", headers=self._auth(), json=dict(
                task_id=task["task_id"], attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                session_id=bind["session_id"], objective=task["objective"]))
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.json()["code"], "PRIVATE_WRITER_UNAVAILABLE")
        self.assertFalse(self.agentapi.grants or self.agentapi.sent_messages)

    def test_cancel_requested_holds_slot_until_confirmed_cancelled(self) -> None:
        bind = self.client.post(
            "/api/v1/bridge/sessions/bind",
            json={"conversation_id": "conv-cancel-01"},
            headers=self._auth("leader"),
        ).json()
        task = self.engine.create_task(actor="owner", objective="Cancel test")
        att = self.engine.dispatch_attempt(actor="owner", task_id=task["task_id"], dispatch_id="disp-cancel-01")["attempt"]
        self.client.post(
            "/api/v1/bridge/dispatch",
            json={
                "task_id": task["task_id"],
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "objective": task["objective"],
                "session_id": bind["session_id"],
            },
            headers=self._auth("leader"),
        )

        # Unconfirmed cancel -> CANCEL_REQUESTED, slot STILL held (1/1)
        c1 = self.client.post(
            "/api/v1/bridge/cancel",
            json={"task_id": task["task_id"], "attempt_id": att["attempt_id"], "dispatch_id": att["dispatch_id"], "reason": "stop", "confirm": False},
            headers=self._auth("owner"),
        )
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c1.json()["status"], "CANCEL_REQUESTED")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)

        # Confirmed cancel -> CANCELLED, slot released (0/1)
        c2 = self.client.post(
            "/api/v1/bridge/cancel",
            json={"task_id": task["task_id"], "attempt_id": att["attempt_id"], "dispatch_id": att["dispatch_id"], "reason": "confirmed", "confirm": True},
            headers=self._auth("owner"),
        )
        self.assertEqual(c2.status_code, 403)
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)
        confirm = self.client.post("/api/v1/bridge/report", json=dict(
            task_id=task["task_id"], attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
            report_id="stopped", session_id=bind["session_id"], event_type="CANCELLED"),
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": self.agentapi.grants[att["attempt_id"]]})
        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(confirm.json()["attempt"]["status"], "CANCELLED")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 0)

    def test_v1_accept_script_fails_closed_when_bridge_offline(self) -> None:
        script = Path(__file__).resolve().parents[1] / "scripts" / "v1_accept.py"
        proc = subprocess.run(
            [sys.executable, str(script), "bridge", "--url", "http://127.0.0.1:19999"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("LIVE_BRIDGE_UNAVAILABLE", proc.stdout)

    def test_real_agentapi_send_message_fails_closed_without_running_cli(self) -> None:
        from unittest.mock import patch
        from meowteam.v1.engine import EngineError
        from meowteam.v1.neon_bridge import RealAgentApiClient

        client = RealAgentApiClient(binary="agentapi.bat")
        with patch("subprocess.run") as run:
            for as_user in (True, False):
                with self.assertRaises(EngineError) as error:
                    client.send_message("conv-1", "fixture", as_user=as_user)
                self.assertEqual(error.exception.code, "EXECUTION_ADMISSION_REQUIRED")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
