"""Tests for V2 Workbench Settings DeepSeek API Key configuration & live balance sync."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "settings-deepseek-owner-secret-" + "s" * 24


def _start_fake_deepseek_server(balance_getter):
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append({"path": self.path, "auth": self.headers.get("Authorization")})
            payload = balance_getter()
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, seen


class SettingsDeepSeekKeyTests(unittest.TestCase):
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

        # Intentionally omit collector_secret & v1_quota_observations_path to verify auto-provisioning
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

    def _login_session(self, code: str = "ds-settings-otp-0001") -> dict[str, str]:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def _clean_env(self) -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}

    def test_settings_deepseek_key_lifecycle_and_dual_sync(self) -> None:
        current_balance = ["88.50"]
        srv, thr, seen = _start_fake_deepseek_server(
            lambda: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": current_balance[0]}],
            }
        )
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"

        self.assertTrue((self.state / "collector_secret.local.txt").is_file())
        sess = self._login_session()

        with patch.dict(os.environ, self._clean_env(), clear=True):
            # 1. Initial GET is unconfigured
            g0 = self.hub.get("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(g0.status_code, 200, g0.text)
            self.assertFalse(g0.json()["configured"])
            self.assertIsNone(g0.json()["masked_key"])
            self.assertIsNone(g0.json()["source"])
            self.assertEqual(g0.json()["pool"]["effective_availability"], "UNKNOWN")

            # Refresh without key -> 409 DEEPSEEK_KEY_MISSING
            r0 = self.hub.post("/api/v1/engine/settings/deepseek-quota/refresh", json={}, headers=sess)
            self.assertEqual(r0.status_code, 409, r0.text)
            self.assertEqual(r0.json()["code"], "DEEPSEEK_KEY_MISSING")

            # 2. Invalid / non-ASCII / short / whitespace keys -> 422
            for bad_key in ("short", "sk-中文测试1234", "sk-has space 1234", "sk-ctrl\n123456"):
                bad_res = self.hub.post(
                    "/api/v1/engine/settings/deepseek-quota",
                    json={"api_key": bad_key},
                    headers=sess,
                )
                self.assertEqual(bad_res.status_code, 422, f"{bad_key!r}: {bad_res.text}")
                self.assertNotIn(bad_key, bad_res.text)

            # 3. POST valid key -> saves file, masks output, updates BOTH /api/hub/quotas and /api/v1/engine/pools/deepseek
            raw_key = "sk-live-secret-abcdef1234"
            p_res = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": f"  {raw_key}  "},
                headers=sess,
            )
            self.assertEqual(p_res.status_code, 200, p_res.text)
            self.assertNotIn(raw_key, p_res.text)
            pdata = p_res.json()
            self.assertTrue(pdata["saved"])
            self.assertTrue(pdata["configured"])
            self.assertEqual(pdata["masked_key"], "sk-••••1234")
            self.assertEqual(pdata["source"], "settings_file")
            self.assertTrue(pdata["collect"]["ok"])
            self.assertEqual(pdata["collect"]["target_total"], "88.50")
            self.assertTrue(self.hub_app.state.deepseek_key_file.is_file())
            self.assertEqual(seen[-1]["auth"], f"Bearer {raw_key}")

            # Verify GET /api/hub/quotas reflects live CNY snapshot
            q_res = self.hub.get("/api/hub/quotas", headers=sess)
            self.assertEqual(q_res.status_code, 200, q_res.text)
            self.assertNotIn(raw_key, q_res.text)
            ds_group = next(g for g in q_res.json()["groups"] if g["id"] == "deepseek")
            self.assertEqual(ds_group["status"], "snapshot")
            self.assertEqual(ds_group["metrics"][0]["value"], 88.5)

            # Verify GET /api/v1/engine/pools/deepseek reflects AVAILABLE
            pool_res = self.hub.get("/api/v1/engine/pools/deepseek", headers=sess)
            self.assertEqual(pool_res.status_code, 200, pool_res.text)
            self.assertEqual(pool_res.json()["effective_availability"], "AVAILABLE")

            # 4. POST refresh works without re-sending key
            current_balance[0] = "105.25"
            ref_res = self.hub.post("/api/v1/engine/settings/deepseek-quota/refresh", json={}, headers=sess)
            self.assertEqual(ref_res.status_code, 200, ref_res.text)
            self.assertNotIn(raw_key, ref_res.text)
            self.assertTrue(ref_res.json()["collect"]["ok"])
            self.assertEqual(ref_res.json()["collect"]["target_total"], "105.25")
            q2 = next(g for g in self.hub.get("/api/hub/quotas", headers=sess).json()["groups"] if g["id"] == "deepseek")
            self.assertEqual(q2["metrics"][0]["value"], 105.25)

            # 5. DELETE removes key file and returns configured=False
            del_res = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(del_res.status_code, 200, del_res.text)
            self.assertTrue(del_res.json()["cleared"])
            self.assertFalse(del_res.json()["configured"])
            self.assertIsNone(del_res.json()["masked_key"])
            self.assertFalse(self.hub_app.state.deepseek_key_file.exists())

            g1 = self.hub.get("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertFalse(g1.json()["configured"])

    def test_auth_csrf_origin_and_workbench_ui_elements(self) -> None:
        # Unauthenticated GET / POST / DELETE -> 401
        self.assertEqual(self.hub.get("/api/v1/engine/settings/deepseek-quota").status_code, 401)
        self.assertEqual(
            self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": "sk-unauth-123456"},
                headers={"Origin": ORIGIN},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers={"Origin": ORIGIN}).status_code,
            401,
        )

        # Missing Origin on mutating POST / DELETE -> 403
        sess = self._login_session("ds-settings-otp-0002")
        no_origin_hdrs = {"X-CSRF-Token": sess["X-CSRF-Token"]}
        self.assertEqual(
            self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": "sk-no-origin-1234"},
                headers=no_origin_hdrs,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=no_origin_hdrs).status_code,
            403,
        )

        # Missing CSRF token on session POST -> 403
        self.assertEqual(
            self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": "sk-no-csrf-12345"},
                headers={"Origin": ORIGIN},
            ).status_code,
            403,
        )

        # Verify workbench HTML & JS contain Settings DeepSeek UI & obey CSP (no inline handlers)
        html = self.hub.get("/").text
        js = self.hub.get("/workbench.js").text
        for elem_id in (
            'id="v2-ds-key-status"',
            'id="v2-ds-api-key-input"',
            'id="v2-ds-key-save-btn"',
            'id="v2-ds-key-refresh-btn"',
            'id="v2-ds-key-clear-btn"',
            'id="v2-ds-key-feedback"',
        ):
            self.assertIn(elem_id, html)
        self.assertNotIn("onclick=", html.lower())
        self.assertIn("/api/v1/engine/settings/deepseek-quota", js)
        self.assertIn("loadDeepSeekSettings", js)


if __name__ == "__main__":
    unittest.main()
