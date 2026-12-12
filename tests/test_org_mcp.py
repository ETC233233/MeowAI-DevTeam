import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.unified import build_hub
from meowteam.v1.cockpit import COCKPIT_HEARTBEAT_TTL_SECONDS

ORIGIN = "http://127.0.0.1:8770"
OWNER = "org-mcp-test-owner-not-a-production-credential"
MEMBERS = "/api/hub/org/members"
HEARTBEAT = "/api/v1/cockpit/mcp/heartbeat"


def auth(token):
    return {"Authorization": f"Bearer {token}", "Origin": ORIGIN}


class OrgMcpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.app = build_hub((), state_dir=root / "hub", bootstrap_dir=root / "boot",
                             owner_token=OWNER, require_default_leader=False, enable_deepseek_dispatch=False)
        self.client = self.enterContext(TestClient(self.app, base_url=ORIGIN))
        self.owner = auth(OWNER)
        code = "org-mcp-test-browser-otp"
        otp = root / "boot" / (hashlib.sha256(code.encode()).hexdigest() + ".json")
        otp.write_text(json.dumps({"role": "leader", "expires_at": time.time() + 600}), encoding="utf-8")
        res = self.client.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200)
        self.browser = {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def issue(self, app, model, session, *, ttl=600):
        response = self.client.post("/api/v1/cockpit/mcp/bindings", json={
            "client_app": app, "model_id": model, "session_id": session, "ttl_seconds": ttl,
        }, headers=self.owner)
        self.assertEqual(response.status_code, 201)
        return response.json()

    def member_body(self, member_id, binding):
        return {
            "member_id": member_id, "name": "Same display name", "provider": "owner-approved-test-provider",
            "role": "member", "client_kind": binding["client_app"], "model": binding["model_id"],
            "session_id": binding["session_id"], "mcp_binding_id": binding["binding_id"],
        }

    def register(self, member_id, binding):
        self.assertEqual(self.client.post(MEMBERS, json=self.member_body(member_id, binding),
                                          headers=self.owner).status_code, 201)

    def heartbeat(self, binding, status, **scope):
        return self.client.post(HEARTBEAT, json={"live_status": status, **scope},
                                 headers=auth(binding["mcp_token"]))

    def members(self):
        r = self.client.get("/api/hub/org", headers=self.browser)
        self.assertEqual(r.status_code, 200)
        tree = r.json()
        self.assertNotIn("mcp_token", r.text)
        self.assertNotIn("token_hash", r.text)
        return {m["member_id"]: m for g in tree["groups"] for m in g["members"]}

    def test_leader_proposes_but_never_dispatches(self):
        binding = self.issue("chatgpt", "gpt-6.2-sol", "leader-team")
        engine = self.app.state.v1_engine
        task = engine.create_task(actor="leader", objective="repair")
        request = dict(task_id=task["task_id"], kind="bugfix", model="gemini-neon",
                       reviewer="gemini-hydrogen", reason="独立复核")
        path = "/api/v1/engine/team/"
        headers = auth(binding["mcp_token"])
        self.assertEqual(self.client.post(path+"propose", json=request, headers=headers).status_code, 403)
        body = dict(self.member_body("bound-leader", binding), role="leader")
        self.assertEqual(self.client.post(MEMBERS, json=body, headers=self.owner).status_code, 201)
        result = self.client.post(path+"propose", json=request, headers=headers)
        self.assertEqual(result.status_code, 201, result.text)
        self.assertFalse(result.json()["executed"])
        query = dict(task_id=task["task_id"], kind="bugfix", mode="leader")
        self.assertEqual(self.client.post(path+"save", json=query, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(path+"save", json=query, headers=self.browser).status_code, 200)
        preview = self.client.post(path+"preview", json=query, headers=self.browser).json()
        self.assertEqual(preview["saved"]["mode"], "leader")
        self.assertEqual(preview["reason"], request["reason"])
        self.assertIn("额度未就绪", preview["blockers"])
        self.assertNotIn(binding["mcp_token"], str(preview))
        self.assertFalse(engine.list_attempts())
        with patch.object(engine, "_now", return_value=time.time()+910):
            expired = self.client.post(path+"preview", json=query, headers=self.browser).json()
        self.assertFalse(expired["model"])

    def test_chatgpt_and_deepseek_update_only_explicit_members(self):
        gpt = self.issue("chatgpt", "gpt-6.2-sol", "chat-one")
        deepseek = self.issue("deepseek_harness", "deepseek-v4.1-flash-1017", "deepseek-one")
        self.register("gpt-leader", gpt)
        self.register("deepseek-coordinator", deepseek)
        expected = {"gpt-leader": ("ACTIVE", "ONLINE"), "deepseek-coordinator": ("RUNNING_TOOL", "BUSY")}
        for mid, binding in [("gpt-leader", gpt), ("deepseek-coordinator", deepseek)]:
            for _ in range(2):
                self.assertEqual(self.heartbeat(binding, expected[mid][0], observed_model="fake alias").status_code, 200)
        members = self.members()
        self.assertEqual(set(members), set(expected))
        for mid, (_, status) in expected.items():
            record = members[mid]
            self.assertEqual(record["status"], status)
            self.assertEqual(record["status_source"], "mcp_heartbeat")
            self.assertGreater(record["status_at"], 0)
            self.assertEqual(record["provider"], "owner-approved-test-provider")
        for wire, expected_status in [("IDLE", "IDLE"), ("SLEEPING", "SLEEPING"),
                                       ("WAITING_APPROVAL", "NEEDS_APPROVAL"), ("ERROR", "ERROR"),
                                       ("OFFLINE", "OFFLINE")]:
            self.assertEqual(self.heartbeat(gpt, wire).status_code, 200)
            self.assertEqual(self.members()["gpt-leader"]["status"], expected_status)

    def test_same_model_sessions_and_duplicate_bindings_are_distinguished(self):
        one = self.issue("chatgpt", "gpt-6.2-sol", "chat-one")
        two = self.issue("chatgpt", "gpt-6.2-sol", "chat-two")
        self.register("one", one)
        self.register("two", two)
        for candidate in (one, self.issue("chatgpt", "gpt-6.2-sol", "chat-one")):
            res = self.client.post(MEMBERS, json=self.member_body("duplicate", candidate), headers=self.owner)
            self.assertEqual(res.status_code, 409)
            # A second token for the same scope still needs explicit Owner rotation.
            if candidate is not one:
                self.assertEqual(self.heartbeat(candidate, "ERROR").status_code, 200)
                self.assertEqual(self.members()["one"]["status"], "OFFLINE")
        self.assertEqual(self.heartbeat(one, "RUNNING_TOOL").status_code, 200)
        self.assertEqual(self.heartbeat(two, "IDLE").status_code, 200)
        self.assertEqual(self.heartbeat(one, "ERROR", session_id="chat-two").status_code, 403)
        members = self.members()
        self.assertEqual({key: val["status"] for key, val in members.items()}, {"one": "BUSY", "two": "IDLE"})
        store = self.app.state.org
        store.record_mcp_heartbeat(binding_id=one["binding_id"], client_app=one["client_app"],
                                   model_id=one["model_id"], session_id=one["session_id"],
                                   status="ERROR", observed_at=members["one"]["status_at"] - 0.01)
        self.assertEqual(self.members()["one"]["status"], "BUSY")

    def test_no_heartbeat_unmapped_expired_revoked_and_identity_changes(self):
        active = self.issue("chatgpt", "gpt-6.2-sol", "chat-one")
        short = self.issue("deepseek_harness", "deepseek-v4.1-flash-1017", "deepseek-one", ttl=60)
        self.register("active", active)
        self.register("short", short)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertTrue(all(row["status"] == "OFFLINE" for row in self.members().values()))
        self.assertEqual(self.client.post(HEARTBEAT, json={}, headers=auth("unknown-token")).status_code, 401)
        stray = self.issue("chatgpt", "gpt-6.2-sol", "stray-session")
        self.assertEqual(self.heartbeat(stray, "ACTIVE").status_code, 200)
        self.assertEqual(self.members()["active"]["status"], "OFFLINE")
        self.assertEqual(self.heartbeat(active, "ACTIVE").status_code, 200)
        self.assertEqual(self.heartbeat(short, "ACTIVE").status_code, 200)
        seen = self.members()["active"]["status_at"]
        expired_at = seen + COCKPIT_HEARTBEAT_TTL_SECONDS + 1
        with (patch("meowteam.unified.time.time", return_value=expired_at),
              patch.object(self.app.state.cockpit, "_clock", return_value=expired_at)):
            members = self.members()
            self.assertTrue(members["active"]["mcp_binding_active"])
            self.assertFalse(members["short"]["mcp_binding_active"])
            self.assertTrue(all(row["status"] == "OFFLINE" for row in members.values()))
            self.assertEqual(self.heartbeat(short, "ONLINE").status_code, 401)
        engine = self.app.state.v1_engine
        with engine._lock:
            engine._conn.execute("UPDATE cockpit_mcp_bindings SET status='REVOKED' WHERE binding_id=?",
                                 (active["binding_id"],))
        self.assertEqual(self.members()["active"]["status"], "OFFLINE")
        edit = self.member_body("active", active)
        edit["session_id"] = "changed-session"
        edit.pop("mcp_binding_id")
        self.assertEqual(self.client.post(MEMBERS, json=edit, headers=self.owner).status_code, 409)
        edit["mcp_binding_id"] = None
        self.assertEqual(self.client.post(MEMBERS, json=edit, headers=self.owner).status_code, 201)
        self.assertIsNone(self.members()["active"]["mcp_binding_id"])

    def test_only_owner_can_register_or_change_role_and_binding(self):
        binding = self.issue("chatgpt", "gpt-6.2-sol", "chat-one")
        body = self.member_body("owner-managed", binding)
        mismatch = {**body, "session_id": "wrong-session"}
        self.assertEqual(self.client.post(MEMBERS, json=mismatch, headers=self.owner).status_code, 422)
        for headers in (self.browser, auth("arbitrary-bearer"), auth(binding["mcp_token"])):
            self.assertEqual(self.client.post(MEMBERS, json=body, headers=headers).status_code, 403)
        forged_status = {**body, "status": "ONLINE"}
        self.assertEqual(self.client.post(MEMBERS, json=forged_status, headers=self.owner).status_code, 422)
        self.assertEqual(self.members(), {})
        self.register("owner-managed", binding)
        updated = {**body, "role": "leader"}
        for headers in (self.browser, auth("arbitrary-bearer"), auth(binding["mcp_token"])):
            self.assertEqual(self.client.post(MEMBERS, json=updated, headers=headers).status_code, 403)
        self.assertEqual(self.members()["owner-managed"]["role"], "member")
        self.assertEqual(self.client.post(MEMBERS, json=updated, headers=self.owner).status_code, 201)
        self.assertEqual(self.members()["owner-managed"]["role"], "leader")
