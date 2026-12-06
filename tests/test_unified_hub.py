import tempfile, unittest
from pathlib import Path
import httpx
from starlette.testclient import TestClient
from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, BridgeMount, build_hub

class UnifiedHubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True); self.addCleanup(self.tmp.cleanup)
        self.neon = build_app(Path(self.tmp.name)/"n", Config(mode="bridge"), port=8766)
        self.ds = build_app(Path(self.tmp.name)/"d", Config(mode="bridge"), port=18765)
        self.mk = build_app(Path(self.tmp.name)/"m", Config(mode="mock"), port=8765)
        for a in (self.neon, self.ds, self.mk):
            cm = TestClient(a); cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)
        apps = {"127.0.0.1:8766": self.neon, "127.0.0.1:18765": self.ds, "127.0.0.1:8765": self.mk}
        async def disp(req: httpx.Request):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[f"{req.url.host}:{req.url.port}"]), base_url=f"http://{req.url.host}:{req.url.port}") as c:
                return await c.request(req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content)
        ms = (*MOUNTS, BridgeMount("oldmock","M",8765,frozenset({"gemini-neon"})))
        hub_app = build_hub(
            ms,
            port=8770,
            transport=httpx.MockTransport(disp),
            state_dir=Path(self.tmp.name) / "hub",
            bootstrap_dir=Path(self.tmp.name) / "boot",
            require_default_leader=False,
        )
        self.hub = TestClient(hub_app, base_url="http://127.0.0.1:8770")
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)
        self.nt, self.dt = self.neon.state.tokens, self.ds.state.tokens

    def _h(self, t): return {"Authorization": f"Bearer {t}", "Origin": "http://127.0.0.1:8770"}
    def _s(self, a, **k): return {"objective":"o","context":"c","acceptance_criteria":["ok"],"assignee":a,**k}

    def test_routing_isolation_and_block_misdispatch(self):
        self.assertEqual(self.hub.post("/api/hub/neon/tasks", json=self._s("gemini-neon"), headers=self._h(self.nt["leader"])).status_code, 201)
        self.assertEqual(self.hub.post("/api/hub/deepseek/tasks", json=self._s("deepseek"), headers=self._h(self.dt["leader"])).status_code, 201)
        for b, a, t in (("neon","deepseek",self.nt["leader"]), ("deepseek","gemini-neon",self.dt["leader"]), ("deepseek","gemini-hydrogen",self.dt["leader"]), ("neon","codex",self.nt["leader"])):
            self.assertEqual(self.hub.post(f"/api/hub/{b}/tasks", json=self._s(a), headers=self._h(t)).status_code, 403)
        self.assertEqual(len(self.hub.get("/api/hub/neon/tasks", headers=self._h(self.nt["leader"])).json()["tasks"]), 1)
        self.assertEqual(len(self.hub.get("/api/hub/deepseek/tasks", headers=self._h(self.dt["leader"])).json()["tasks"]), 1)

    def test_hydrogen_is_routed_with_its_own_role(self):
        listing = self.hub.get("/api/hub/bridges").json()
        self.assertIn("gemini-hydrogen", listing["bridges"][0]["allowed_assignees"])
        self.assertNotIn("codex", listing["bridges"][0]["allowed_assignees"])
        result = self.hub.post("/api/hub/neon/tasks", json=self._s("gemini-hydrogen"), headers=self._h(self.nt["leader"]))
        self.assertEqual(result.status_code, 201)
        task_id = result.json()["task_id"]
        url = f"/api/hub/neon/tasks/{task_id}"
        self.assertEqual(self.hub.get(url, headers=self._h(self.nt["gemini-neon"])).status_code, 404)
        detail = self.hub.get(url, headers=self._h(self.nt["gemini-hydrogen"]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["assignee"], "gemini-hydrogen")

    def test_claude_gate_no_escalation_and_token_isolation(self):
        self.assertEqual(self.hub.post("/api/hub/neon/tasks", json=self._s("claude"), headers=self._h(self.nt["leader"])).status_code, 403)
        c = self.hub.post("/api/hub/neon/tasks", json=self._s("claude", complex_engineering=True), headers=self._h(self.nt["leader"]))
        self.assertEqual(c.status_code, 201); tid = c.json()["task_id"]; self.assertEqual(c.json()["status"], "pending_owner")
        self.assertEqual(self.hub.post(f"/api/hub/neon/tasks/{tid}/verdict/execution", json={"approve":True,"reason":"x"}, headers=self._h(self.nt["leader"])).status_code, 403)
        self.assertEqual(self.hub.post(f"/api/hub/neon/tasks/{tid}/verdict/execution", json={"approve":True,"reason":"x"}, headers=self._h(self.dt["owner"])).status_code, 401)
        ok = self.hub.post(f"/api/hub/neon/tasks/{tid}/verdict/execution", json={"approve":True,"reason":"ok"}, headers=self._h(self.nt["owner"]))
        self.assertEqual(ok.status_code, 200); self.assertEqual(ok.json()["status"], "queued")

    def test_rejects_mock_upstream(self):
        self.assertEqual(self.hub.post("/api/hub/oldmock/tasks", json=self._s("gemini-neon"), headers=self._h(self.mk.state.tokens["leader"])).status_code, 409)

    def test_requires_post_origin_and_never_accepts_client_target(self):
        a=self._h(self.nt["leader"])
        self.assertEqual(self.hub.post("/api/hub/neon/tasks",json=self._s("gemini-neon"),headers={"Authorization":a["Authorization"]}).status_code,403)
        self.assertEqual(self.hub.post("/api/hub/neon/tasks",json=self._s("gemini-neon",target="invalid"),headers=a).status_code,422)
        self.assertEqual(self.hub.get("/api/hub/not-a-mount/me",headers=a).status_code,404)
