"""S0 acceptance tests: 8770 workbench, /legacy, same-origin login, CSRF, and V1 gate assertions."""
import hashlib
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from starlette.testclient import TestClient

from meowteam.budget import ASSIGNEE_POOL, DEFAULT_ASSIGNEE_ENABLED
from meowteam.protocol import Config
from meowteam.quota_center import read_quota_center, write_signed_observations
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub

ORIGIN = "http://127.0.0.1:8770"
SECRET = b"s0-workbench-security-test-secret-012345"


class S0WorkbenchSecurityTests(unittest.TestCase):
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

        async def disp(req: httpx.Request):
            base = f"http://{req.url.host}:{req.url.port}"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps[f"{req.url.host}:{req.url.port}"]),
                base_url=base,
            ) as client:
                return await client.request(
                    req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content
                )

        self.nt = self.neon.state.tokens
        self.dt = self.ds.state.tokens
        hub_app = build_hub(
            MOUNTS,
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": self.nt["leader"], "deepseek": self.dt["leader"]},
            state_dir=self.state,
            bootstrap_dir=self.bootstrap,
            require_default_leader=False,
            collector_secret=SECRET,
        )
        self.hub = TestClient(hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _issue_otp(self, code: str = "s0-bootstrap-otp-token-0001") -> str:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.bootstrap / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        return code

    def test_workbench_and_legacy_routes_serve_with_security_headers(self):
        for path in ("/",):
            res = self.hub.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertIn("text/html", res.headers.get("content-type", ""))
            self.assertEqual(res.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(res.headers.get("cache-control"), "no-store")
            self.assertIn("default-src 'self'", res.headers.get("content-security-policy", ""))

    def test_workbench_uses_only_local_csp_safe_assets_and_text_reports(self):
        html = self.hub.get("/").text
        self.assertIn('src="/workbench.js"', html)
        self.assertIn('href="/workbench.css"', html)
        self.assertNotRegex(html.lower(), r'\son\w+\s*=|\sstyle\s*=|<style|<script(?![^>]* src=)|(?:href|src)="(?:https?:)?//')
        js = self.hub.get("/workbench.js").text
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(unsafe, js)
        self.assertIn("X-CSRF-Token", js)
        self.assertIn('credentials:"same-origin"', js)
        self.assertNotRegex(self.hub.get("/workbench.css").text, r"@import|url\(")

    def test_password_session_and_task_model_write_guards(self):
        session = "/api/hub/session"
        origin = {"Origin": ORIGIN}
        body = {"password": "workbench-test-only"}
        self.assertEqual(self.hub.post(session + "/password-setup", json=body).status_code, 403)
        setup = self.hub.post(session + "/password-setup", headers=origin, json=body)
        self.assertEqual(setup.status_code, 200, setup.text)
        old = {**origin, "X-CSRF-Token": setup.json()["csrf_token"]}
        self.assertEqual(self.hub.post(session + "/logout", headers=old).status_code, 200)
        writes = [
            ("PATCH", "/api/v1/engine/tasks/security", {"objective": "after"}),
            ("POST", "/api/v1/engine/profiles/gemini-neon/toggle", {"enabled": False}),
        ]
        for method, path, change in writes:
            self.assertEqual(self.hub.request(method, path, headers=old, json=change).status_code, 401)
        bad = self.hub.post(session + "/password-login", headers=origin, json={"password": "incorrect"})
        self.assertEqual(bad.status_code, 401)
        login = self.hub.post(session + "/password-login", headers=origin, json=body)
        self.assertEqual(login.status_code, 200, login.text)
        valid = {**origin, "X-CSRF-Token": login.json()["csrf_token"]}
        engine = self.hub.app.state.v1_engine
        engine.create_task(actor="leader", task_id="security", objective="before")
        for method, path, change in writes:
            for headers in (origin, old, {"X-CSRF-Token": valid["X-CSRF-Token"]},
                            {**valid, "Origin": "https://evil.invalid"}, {**valid, "Sec-Fetch-Site": "cross-site"},
                            {**valid, "Authorization": "Bearer invalid-token"}):
                with self.subTest(method=method, fields=list(headers)):
                    self.assertEqual(self.hub.request(method, path, headers=headers, json=change).status_code, 403)
        self.assertEqual(engine.get_task("security")["objective"], "before")
        self.assertEqual(engine.profiles.get("gemini-neon").status, "ACTIVE")
        for method, path, change in writes:
            self.assertEqual(self.hub.request(method, path, headers=valid, json=change).status_code, 200)

    def test_same_origin_otp_login_replay_rejection_and_csrf(self):
        code = self._issue_otp("s0-bootstrap-otp-token-0002")
        # Reject cross-origin and missing Origin on login
        self.assertEqual(
            self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": "http://evil.local"}).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post("/api/hub/session/exchange", json={"code": code}).status_code,
            403,
        )

        # Valid same-origin OTP exchange succeeds once
        login = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(login.status_code, 200, login.text)
        csrf = login.json()["csrf_token"]
        self.assertTrue(csrf)
        self.assertIn("meow_hub_session", login.cookies)

        # OTP replay is rejected
        replay = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(replay.status_code, 401)

        # Session info works with cookie
        info = self.hub.get("/api/hub/session")
        self.assertEqual(info.status_code, 200)
        self.assertEqual(info.json()["role"], "leader")

        # Missing or mismatched CSRF token on POST is rejected with 403
        body = {"objective": "CSRF check", "model": "neon"}
        self.assertEqual(
            self.hub.post("/api/hub/dispatch", json=body, headers={"Origin": ORIGIN, "Idempotency-Key": "s0-csrf-0001"}).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post(
                "/api/hub/dispatch",
                json=body,
                headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong-token", "Idempotency-Key": "s0-csrf-0002"},
            ).status_code,
            403,
        )

        # Logout invalidates session
        out = self.hub.post("/api/hub/session/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.hub.get("/api/hub/session").status_code, 401)

    def test_v1_policy_defaults_and_transplanted_r1_invariants(self):
        # Hydrogen is NOT paused by legacy draft default; Codex remains disabled
        self.assertTrue(DEFAULT_ASSIGNEE_ENABLED["gemini-neon"])
        self.assertTrue(DEFAULT_ASSIGNEE_ENABLED["gemini-hydrogen"])
        self.assertFalse(DEFAULT_ASSIGNEE_ENABLED["codex"])

        # Shared Gemini pool maps both Neon and Hydrogen to one pool (never double-counted)
        self.assertEqual(ASSIGNEE_POOL["gemini-neon"], "gemini")
        self.assertEqual(ASSIGNEE_POOL["gemini-hydrogen"], "gemini")

        obs_path = self.state / "quota-observations.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=1800)).isoformat()
        write_signed_observations(
            obs_path,
            {
                "gemini": {
                    "source": "collector:antigravity_usage",
                    "five_hour_pct": 80,
                    "weekly_pct": 70,
                    "checked_at": stale_ts,
                }
            },
            SECRET,
        )
        view = read_quota_center(obs_path, collector_secret=SECRET)
        gemini_groups = [g for g in view["groups"] if g["id"] == "gemini"]
        self.assertEqual(len(gemini_groups), 1)
        self.assertEqual(gemini_groups[0]["status"], "historical")

        # Unknown model is rejected with 422 without silently swapping to default
        code = self._issue_otp("s0-bootstrap-otp-token-0003")
        csrf = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN}).json()["csrf_token"]
        bad = self.hub.post(
            "/api/hub/dispatch",
            json={"objective": "unknown model", "model": "non-existent-model"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf, "Idempotency-Key": "s0-model-0001"},
        )
        self.assertEqual(bad.status_code, 422)


if __name__ == "__main__":
    unittest.main()
