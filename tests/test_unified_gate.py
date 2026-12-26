import hashlib
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.quota_center import write_signed_observations
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub

ORIGIN = "http://127.0.0.1:8770"
TEST_COLLECTOR_SECRET = b"s0-unified-gate-test-secret-0123456789"
TEST_OWNER_TOKEN = "s0-unified-gate-test-owner-0123456789"


def write_snapshot(path: Path, **overrides) -> None:
    now = datetime.now(timezone.utc).isoformat()
    data = {
        "gemini": {
            "source": "collector:antigravity_usage",
            "five_hour_pct": 100,
            "weekly_pct": 89,
            "checked_at": now,
        },
        "antigravity_claude_gpt": {
            "source": "collector:antigravity_usage",
            "five_hour_pct": 92,
            "weekly_pct": 55,
            "checked_at": now,
        },
        "deepseek": {
            "source": "collector:deepseek_wallet",
            "balance_cny": 14.89,
            "today_cny": 0.56,
            "checked_at": now,
        },
        "work_codex": {
            "source": "collector:openai_usage",
            "five_hour_pct": 1,
            "weekly_pct": 34,
            "checked_at": now,
        },
    }
    data.update(overrides)
    write_signed_observations(path, data, TEST_COLLECTOR_SECRET)


class UnifiedGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = root / "hub"
        self.bootstrap = root / "boot"
        self.neon = build_app(root / "n", Config(mode="bridge"), port=8766)
        self.ds = build_app(root / "d", Config(mode="bridge"), port=18765)
        for app in (self.neon, self.ds):
            cm = TestClient(app)
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)
        apps = {"127.0.0.1:8766": self.neon, "127.0.0.1:18765": self.ds}

        self.drop_task_receipt = False
        self.task_sends = 0

        async def disp(req: httpx.Request):
            if req.method == "POST" and req.url.path == "/api/v1/tasks":
                self.task_sends += 1
                if self.drop_task_receipt:
                    return httpx.Response(502, json={"detail": "fixture transport result unknown"})
            base = f"http://{req.url.host}:{req.url.port}"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[f"{req.url.host}:{req.url.port}"]), base_url=base) as c:
                return await c.request(req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content)

        self.nt = self.neon.state.tokens
        self.dt = self.ds.state.tokens
        self.hub = TestClient(
            build_hub(
                MOUNTS,
                port=8770,
                transport=httpx.MockTransport(disp),
                bridge_tokens={"neon": self.nt["leader"], "deepseek": self.dt["leader"]},
                state_dir=self.state,
                bootstrap_dir=self.bootstrap,
                require_default_leader=False,
                collector_secret=TEST_COLLECTOR_SECRET,
                owner_token=TEST_OWNER_TOKEN,
            ),
            base_url="http://127.0.0.1:8770",
        )
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub.app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _session(self):
        code = "unified-gate-test-code-01"
        record = {"role": "leader", "expires_at": time.time() + 600}
        name = hashlib.sha256(code.encode("utf-8")).hexdigest() + ".json"
        (self.bootstrap / name).write_text(json.dumps(record), encoding="utf-8")
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"X-CSRF-Token": res.json()["csrf_token"], "Origin": ORIGIN}

    def _dispatch(self, sess, model="default", key="idem-gate-0001", **extra):
        body = {"objective": "验证额度门禁接线", "model": model, **extra}
        return self.hub.post("/api/hub/dispatch", json=body, headers={**sess, "Idempotency-Key": key})

    def test_dispatch_denied_when_quota_unknown(self):
        sess = self._session()
        res = self._dispatch(sess)
        self.assertEqual(res.status_code, 403, res.text)
        self.assertEqual(res.json()["code"], "QUOTA_UNKNOWN")
        listed = self.hub.get("/api/hub/neon/tasks", headers={"Authorization": f"Bearer {self.nt['leader']}"})
        self.assertEqual(len(listed.json()["tasks"]), 0)

    def test_dispatch_reserves_and_commits_with_snapshot(self):
        write_snapshot(self.state / "quota-observations.json")
        sess = self._session()
        res = self._dispatch(sess)
        self.assertEqual(res.status_code, 201, res.text)
        quotas = self.hub.get("/api/hub/quotas", headers=sess).json()
        self.assertIn("budget", quotas)
        gemini = quotas["budget"]["pools"]["gemini"]
        self.assertGreater(gemini["committed"], 0)
        self.assertEqual(gemini["reserved"], 0)

    def test_shared_quota_cannot_spend_same_observation_after_settlement(self):
        path = self.state / "quota-observations.json"
        row = {"source": "collector:antigravity_usage", "five_hour_pct": 1,
               "weekly_pct": 20, "checked_at": datetime.now(timezone.utc).isoformat()}
        write_snapshot(path, gemini=row)
        session = self._session()
        self.assertEqual(self._dispatch(session, key="shared-first").status_code, 201)
        # Both Neon and Hydrogen draw from the same pool, irrespective of member budget.
        response = self.hub.get("/api/hub/budget/preflight?assignee=gemini-hydrogen", headers=session)
        self.assertEqual(response.json()["code"], "QUOTA_EXHAUSTED", response.text)
        response = self._dispatch(session, key="shared-second", objective="second distinct task")
        self.assertEqual(response.json()["code"], "QUOTA_EXHAUSTED", response.text)
        self.assertEqual(self.task_sends, 1)
        # A genuinely later reading includes the earlier settlement. No permanent double deduction.
        row["checked_at"] = datetime.now(timezone.utc).isoformat()
        write_snapshot(path, gemini=row)
        self.assertTrue(self.hub.get("/api/hub/budget/preflight?assignee=gemini-hydrogen",
                                     headers=session).json()["allow"])

    def test_provider_restrictions_reach_budget_preflight(self):
        path = self.state / "quota-observations.json"
        session = self._session()
        now = datetime.now(timezone.utc)
        base = {"source": "collector:deepseek_wallet", "balance_cny": 50, "checked_at": now.isoformat()}
        for fields, code in (({"is_available": False}, "QUOTA_EXHAUSTED"),
                             ({"is_available": "false"}, "QUOTA_UNKNOWN"),
                             ({"error": "collector could not refresh"}, "QUOTA_UNKNOWN"),
                             ({"cooldown_until": (now + timedelta(minutes=1)).isoformat()}, "QUOTA_COOLDOWN"),
                             ({"cooldown_until": "not-a-date"}, "CONFIG_INVALID")):
            with self.subTest(fields=fields):
                write_snapshot(path, deepseek={**base, **fields})
                response = self.hub.get("/api/hub/budget/preflight?assignee=deepseek", headers=session)
                self.assertFalse(response.json()["allow"], response.text)
                self.assertEqual(response.json()["code"], code)
        self.assertEqual(self.task_sends, 0)

    def test_unknown_legacy_receipt_holds_budget_and_denies_fresh_key(self):
        write_snapshot(self.state / "quota-observations.json")
        sess = self._session()
        self.drop_task_receipt = True
        self.assertEqual(self._dispatch(sess).status_code, 502)
        reserved = self.hub.app.state.gate.list_active_reservations()
        self.assertEqual(len(reserved), 1)
        self.assertEqual(self._dispatch(sess).status_code, 409)
        self.assertEqual(self._dispatch(sess, key="idem-gate-other").status_code, 409)
        self.assertEqual(self.task_sends, 1)
        self.assertEqual(self.hub.app.state.gate.list_active_reservations(), reserved)

    def test_budget_preflight_endpoint(self):
        write_snapshot(self.state / "quota-observations.json")
        sess = self._session()
        bearer = {"Authorization": f"Bearer {self.nt['leader']}"}
        self.assertEqual(self.hub.get("/api/hub/budget/preflight?assignee=gemini-neon", headers=bearer).status_code, 401)
        ok = self.hub.get("/api/hub/budget/preflight?assignee=gemini-neon", headers=sess)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(ok.json()["allow"])
        denied = self.hub.get("/api/hub/budget/preflight?assignee=codex", headers=sess)
        self.assertEqual(denied.status_code, 200)
        self.assertFalse(denied.json()["allow"])
        self.assertEqual(denied.json()["code"], "TARGET_DISABLED")

    def test_claude_requires_registered_approval(self):
        write_snapshot(self.state / "quota-observations.json")
        sess = self._session()
        denied = self._dispatch(sess, model="claude", key="idem-gate-0002", complex_engineering=True)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json()["code"], "APPROVAL_REQUIRED")
        auth = {"Authorization": f"Bearer {self.nt['owner']}", "Origin": "http://127.0.0.1:8770"}
        self.assertEqual(self.hub.post("/api/hub/approvals", json={"assignee": "claude"}, headers=sess).status_code, 403)
        self.assertEqual(self.hub.post("/api/hub/approvals", json={"assignee": "claude"}, headers=auth).status_code, 403)
        owner = {**auth, "Authorization": f"Bearer {TEST_OWNER_TOKEN}"}
        created = self.hub.post("/api/hub/approvals", json={"assignee": "claude"}, headers=owner)
        self.assertEqual(created.status_code, 201, created.text)
        allowed = self._dispatch(sess, model="claude", key="idem-gate-0003", complex_engineering=True)
        self.assertEqual(allowed.status_code, 201, allowed.text)

    def test_org_write_requires_owner_and_read_requires_session(self):
        auth = {"Authorization": f"Bearer {self.nt['leader']}", "Origin": "http://127.0.0.1:8770"}
        self.assertEqual(self.hub.get("/api/hub/org", headers=auth).status_code, 401)
        sess = self._session()
        body = {"member_id": "neon-1", "name": "Neon", "model": "gemini-neon", "provider": "antigravity", "group_id": "dev"}
        self.assertEqual(self.hub.post("/api/hub/org/members", json=body, headers=sess).status_code, 403)
        self.assertEqual(self.hub.post("/api/hub/org/members", json=body, headers=auth).status_code, 403)
        owner = {**auth, "Authorization": f"Bearer {TEST_OWNER_TOKEN}"}
        created = self.hub.post("/api/hub/org/members", json=body, headers=owner)
        self.assertEqual(created.status_code, 201, created.text)
        tree = self.hub.get("/api/hub/org", headers=sess)
        self.assertEqual(tree.status_code, 200, tree.text)
        self.assertIn("neon-1", json.dumps(tree.json(), ensure_ascii=False))

    def test_queue_preflight_is_read_only(self):
        sess = self._session()
        res = self.hub.get("/api/hub/queue/preflight", headers=sess)
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertTrue(data["read_only"])
        self.assertTrue(data["gate_enabled"])
        self.assertEqual([b["healthy"] for b in data["bridges"]], [True, True])

    def test_dispatch_pause_switch(self):
        write_snapshot(self.state / "quota-observations.json")
        sess = self._session()
        with mock.patch.dict(os.environ, {"MEOW_HUB_DISPATCH_PAUSED": "1"}):
            res = self._dispatch(sess, key="idem-gate-0004")
            self.assertEqual(res.status_code, 503, res.text)
        ok = self._dispatch(sess, key="idem-gate-0005")
        self.assertEqual(ok.status_code, 201, ok.text)


if __name__ == "__main__":
    unittest.main()
