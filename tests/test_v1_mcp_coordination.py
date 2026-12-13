"""Tests for minimal V1 8770 MCP coordination, member report submission, and read-auth hardening."""
from __future__ import annotations

from pathlib import Path
import secrets
import tempfile
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.mcp_v1 import CockpitHubClient, build_v1_mcp

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = secrets.token_urlsafe(36)


class V1McpCoordinationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        self.neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
        cm = TestClient(self.neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.ASGITransport(app=self.neon),
            bridge_tokens={"neon": self.neon.state.tokens["leader"]},
            state_dir=self.root / "hub",
            bootstrap_dir=self.root / "boot",
            require_default_leader=False,
            v1_db_path=self.root / "v1.sqlite3",
            owner_token=OWNER_TOKEN,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _owner_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {OWNER_TOKEN}", "Origin": ORIGIN}

    def _issue_and_register(
        self,
        *,
        member_id: str,
        name: str,
        provider: str,
        client_app: str,
        model_id: str,
        role: str,
        session_id: str,
    ) -> tuple[str, str]:
        res = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            headers=self._owner_headers(),
            json={
                "client_app": client_app,
                "model_id": model_id,
                "session_id": session_id,
                "ttl_seconds": 3600,
            },
        )
        self.assertEqual(res.status_code, 201, res.text)
        data = res.json()
        binding_id = data["binding_id"]
        token = data["mcp_token"]

        reg = self.hub.post(
            "/api/hub/org/members",
            headers=self._owner_headers(),
            json={
                "member_id": member_id,
                "name": name,
                "provider": provider,
                "role": role,
                "group_id": "meowai",
                "mcp_binding_id": binding_id,
                "client_kind": client_app,
                "model": model_id,
                "session_id": session_id,
            },
        )
        self.assertIn(reg.status_code, (200, 201), reg.text)
        return binding_id, token

    def test_forged_bearer_rejected_on_v1_read_endpoints(self) -> None:
        bad_headers = {"Authorization": "Bearer totally-forged-token-12345", "Origin": ORIGIN}
        for path in (
            "/api/v1/engine/tasks",
            "/api/v1/engine/overview",
            "/api/v1/engine/events",
            "/api/v1/engine/pools/gemini",
        ):
            r = self.hub.get(path, headers=bad_headers)
            self.assertEqual(r.status_code, 403, f"{path} should reject forged bearer, got {r.status_code}")

    def test_leader_mcp_can_create_and_dispatch_while_member_and_owner_only_blocked(self) -> None:
        _, leader_tok = self._issue_and_register(
            member_id="gemini-leader",
            name="Gemini Leader",
            provider="antigravity",
            client_app="antigravity",
            model_id="gemini-neon",
            role="leader",
            session_id="sess-leader-01",
        )
        _, dev_tok = self._issue_and_register(
            member_id="codex-dev",
            name="Codex Dev",
            provider="openai",
            client_app="chatgpt",
            model_id="gpt-6.2-sol",
            role="implementer",
            session_id="sess-dev-01",
        )
        leader_h = {"Authorization": f"Bearer {leader_tok}", "Origin": ORIGIN}
        dev_h = {"Authorization": f"Bearer {dev_tok}", "Origin": ORIGIN}

        # Non-leader MCP cannot create task
        r_forbid = self.hub.post("/api/v1/engine/tasks", headers=dev_h, json={"objective": "Unauthorized task"})
        self.assertEqual(r_forbid.status_code, 403)

        # Leader MCP CAN create task
        r_create = self.hub.post(
            "/api/v1/engine/tasks",
            headers=leader_h,
            json={"objective": "Read-only audit via Leader MCP", "acceptance_criteria": ["Check routes"]},
        )
        self.assertEqual(r_create.status_code, 201, r_create.text)
        task_id = r_create.json()["task_id"]

        # Valid MCP binding CAN read tasks and task detail
        r_list = self.hub.get("/api/v1/engine/tasks", headers=dev_h)
        self.assertEqual(r_list.status_code, 200)
        self.assertTrue(any(t["task_id"] == task_id for t in r_list.json()["tasks"]))
        r_det = self.hub.get(f"/api/v1/engine/tasks/{task_id}", headers=dev_h)
        self.assertEqual(r_det.status_code, 200)

        # Leader MCP CANNOT call Owner-only endpoints (close / approve-merge / reopen)
        r_close = self.hub.post(
            f"/api/v1/engine/tasks/{task_id}/close",
            headers=leader_h,
            json={"close_reason": "Leader trying to close"},
        )
        self.assertEqual(r_close.status_code, 403)

        # Make gemini pool available so dispatch can succeed
        self.hub_app.state.v1_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")

        # Non-leader MCP CANNOT dispatch
        r_dev_disp = self.hub.post(
            "/api/v1/engine/dispatch",
            headers={**dev_h, "Idempotency-Key": "idem-dev-0001"},
            json={"task_id": task_id, "model": "gemini-neon"},
        )
        self.assertEqual(r_dev_disp.status_code, 403)

        # Leader MCP CAN dispatch with Idempotency-Key
        r_disp = self.hub.post(
            "/api/v1/engine/dispatch",
            headers={**leader_h, "Idempotency-Key": "idem-leader-0001"},
            json={"task_id": task_id, "model": "gemini-neon"},
        )
        self.assertEqual(r_disp.status_code, 201, r_disp.text)
        attempt_id = r_disp.json()["attempt"]["attempt_id"]
        dispatch_id = r_disp.json()["attempt"]["dispatch_id"]

        # Idempotent replay returns 200 ALREADY_ACCEPTED
        r_replay = self.hub.post(
            "/api/v1/engine/dispatch",
            headers={**leader_h, "Idempotency-Key": "idem-leader-0001"},
            json={"task_id": task_id, "model": "gemini-neon"},
        )
        self.assertEqual(r_replay.status_code, 200)
        self.assertEqual(r_replay.json()["outcome"], "ALREADY_ACCEPTED")

        # Mismatched model MCP binding CANNOT submit report for gemini-neon attempt
        r_bad_rep = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=dev_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-bad-1",
                "event_type": "PROGRESS",
                "payload": {"note": "wrong member"},
            },
        )
        self.assertEqual(r_bad_rep.status_code, 403)

        # Owner token CANNOT submit member MCP report
        r_owner_rep = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=self._owner_headers(),
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-owner-1",
                "event_type": "PROGRESS",
                "payload": {"note": "owner"},
            },
        )
        self.assertIn(r_owner_rep.status_code, (401, 403))

        # Matching model MCP binding CAN submit PROGRESS report, but CANNOT forge VERIFIED
        r_ok_rep = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=leader_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-ok-1",
                "event_type": "PROGRESS",
                "payload": {"note": "working"},
            },
        )
        self.assertEqual(r_ok_rep.status_code, 200, r_ok_rep.text)
        self.assertEqual(r_ok_rep.json()["outcome"], "RECORDED")

        r_forge_ver = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=leader_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-forge-ver",
                "event_type": "VERIFIED",
                "payload": {},
            },
        )
        self.assertEqual(r_forge_ver.status_code, 403)

    def test_build_v1_mcp_registers_coordination_tools(self) -> None:
        hub = CockpitHubClient(
            client_app="antigravity",
            default_model="gemini-neon",
            session_id="sess-test-01",
            token="tok-ascii-12345",
        )
        mcp = build_v1_mcp(hub)
        names = set(mcp._tool_manager._tools.keys())
        for expected in (
            "cockpit_heartbeat",
            "cockpit_poll_inbox",
            "cockpit_ack_message",
            "cockpit_push_message",
            "cockpit_reply_to_source",
            "v1_list_tasks",
            "v1_get_task",
            "v1_propose_team",
            "v1_create_task",
            "v1_dispatch_task",
            "v1_qa_dispatch",
            "v1_submit_report",
        ):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
