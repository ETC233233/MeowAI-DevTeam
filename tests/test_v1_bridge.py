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
        }
        self.sent_messages: list[dict] = []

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

    def test_l2_session_bind_dispatch_idempotency_status_and_report_dedup(self) -> None:
        # 1. Reject non-Neon model on Stage-1 bridge
        bad_bind = self.client.post(
            "/api/v1/bridge/sessions/bind",
            json={"conversation_id": "conv-1", "requested_model": "claude-sonnet-5.5"},
            headers=self._auth("leader"),
        )
        self.assertEqual(bad_bind.status_code, 403)
        self.assertEqual(bad_bind.json()["code"], "UNSUPPORTED")

        # 2. Bind real Antigravity Neon conversation -> L2 with unverifiable model/effort as None
        bind = self.client.post(
            "/api/v1/bridge/sessions/bind",
            json={"conversation_id": "conv-neon-live-001", "requested_model": "gemini-neon", "requested_effort": "high"},
            headers=self._auth("leader"),
        )
        self.assertEqual(bind.status_code, 201, bind.text)
        bdata = bind.json()
        self.assertEqual(bdata["trust_level"], "L2")
        self.assertIsNone(bdata["verified_model"])
        self.assertIsNone(bdata["verified_effort"])
        self.assertTrue(bdata["session_token"])
        self.assertIn("agentapi:get-conversation-metadata", bdata["verification_basis"])

        # 3. Create task + engine dispatch, then push via 8766 bridge
        task = self.engine.create_task(actor="owner", objective="S1-02 live bridge flow", verify_cmd_id="test_resource_filters")
        att = self.engine.dispatch_attempt(actor="owner", task_id=task["task_id"], dispatch_id="disp-8766-01")["attempt"]
        dispatch_body = {
            "task_id": task["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "objective": task["objective"],
            "workspace_ref": "/tmp/wt-1",
            "base_sha": "f67848a32570bacb8d6dc8549d58ae4ce5ed3a84",
            "model": "gemini-neon",
            "effort": "high",
            "session_id": bdata["session_id"],
            "session_token": bdata["session_token"],
        }
        d1 = self.client.post("/api/v1/bridge/dispatch", json=dispatch_body, headers=self._auth("leader"))
        self.assertEqual(d1.status_code, 201, d1.text)
        self.assertEqual(d1.json()["status"], "ACCEPTED")
        self.assertEqual(len(self.agentapi.sent_messages), 1)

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
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": bdata["session_token"]},
        )
        self.assertEqual(r_forbid.status_code, 403)
        self.assertEqual(r_forbid.json()["code"], "FORBIDDEN_ROLE_TRANSITION")

        # Valid SUBMITTED -> RECORDED, replay -> DUPLICATE
        r1 = self.client.post(
            "/api/v1/bridge/report",
            json=report_body,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": bdata["session_token"]},
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.json()["status"], "RECORDED")

        r2 = self.client.post(
            "/api/v1/bridge/report",
            json=report_body,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": bdata["session_token"]},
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
                "session_token": bind["session_token"],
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
        self.assertEqual(c2.status_code, 200)
        self.assertEqual(c2.json()["status"], "CANCELLED")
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

    def test_real_agentapi_send_message_never_combines_title_and_as_user(self) -> None:
        from unittest.mock import patch
        from meowteam.v1.neon_bridge import RealAgentApiClient

        captured: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        client = RealAgentApiClient(binary="agentapi.bat")
        with patch("subprocess.run", side_effect=fake_run):
            client.send_message("conv-1", "line1\nline2\nline3", title="Ignored When As User", as_user=True)
            client.send_message("conv-1", "line1\nline2", title="System Title", as_user=False)

        self.assertIn("--as-user", captured[0])
        self.assertFalse(any(a.startswith("--title=") for a in captured[0]))
        self.assertEqual(captured[0][-1], "line1 | line2 | line3")
        self.assertNotIn("--as-user", captured[1])
        self.assertIn("--title=System Title", captured[1])
        self.assertEqual(captured[1][-1], "line1 | line2")


if __name__ == "__main__":
    unittest.main()
