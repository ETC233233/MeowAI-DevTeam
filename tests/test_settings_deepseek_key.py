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
from meowteam.v1.quota_collector import write_signed_gemini_observations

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

    def test_owner_statement_is_ephemeral_and_never_grants_admission(self):
        srv, thr, _ = _start_fake_deepseek_server(lambda: {
            "is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "20"}]})
        self.addCleanup(thr.join, 2)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"
        base = "/api/v1/engine/settings/deepseek-quota"
        url = base + "/confirmation"
        owner = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        with patch.dict(os.environ, self._clean_env(), clear=True):
            self.assertEqual(self.hub.get(url, headers=owner).status_code, 409)
            key = "sk-test-secret-1234567890"
            self.assertEqual(self.hub.post(base, headers=owner, json={"api_key": key}).status_code, 200)
            before = self.hub.get(base, headers=owner).json()
            def prepare():
                res = self.hub.get(url, headers=owner)
                self.assertNotIn(key, res.text)
                return {"challenge": res.json()["challenge"]}
            def confirm(data):
                return self.hub.post(url, headers=owner, json=data).status_code
            data = prepare()
            self.assertEqual(confirm(data), 200)
            self.assertEqual(confirm(data), 409)
            after = self.hub.get(base, headers=owner).json()
            self.assertTrue(after["owner_confirmed"])
            self.assertEqual(before["wake_blockers"], after["wake_blockers"])
            data = prepare()
            self.assertEqual(self.hub.delete(url, headers=owner).status_code, 200)
            self.assertEqual(confirm(data), 409)
            self.assertFalse(self.hub.get(base, headers=owner).json()["owner_confirmed"])
            self.assertEqual(confirm(prepare()), 200)
            data = prepare()
            self.assertEqual(self.hub.post(base + "/refresh", headers=owner, json={}).status_code, 200)
            self.assertEqual(confirm(data), 409)
            self.assertFalse(self.hub.get(base, headers=owner).json()["owner_confirmed"])
            self.assertEqual(confirm(prepare()), 200)
            data = prepare()
            self.hub.post(base, headers=owner, json={"api_key": key + "2"})
            self.assertEqual(confirm(data), 409)
            self.assertFalse(self.hub.get(base, headers=owner).json()["owner_confirmed"])
            sess = self._login_session()
            self.assertEqual(self.hub.post(url, headers=sess, json=data).status_code, 403)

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
            self.assertEqual(g0.json()["wallet_query"]["code"], "KEY_MISSING")
            self.assertIn("ACCOUNT_UNVERIFIED", g0.json()["wake_blockers"])
            self.assertIsNone(g0.json()["masked_key"])
            self.assertIsNone(g0.json()["source"])
            self.assertEqual(g0.json()["pool"]["effective_availability"], "UNKNOWN")
            self.assertIsNone(g0.json()["wallet_budget"]["task_cap"])
            self.assertEqual(g0.json()["wallet_budget"]["daily_cap"], 10)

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
            status = self.hub.get("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(status.json()["wallet_query"]["code"], "CURRENT")
            self.assertEqual(status.json()["wallet_query"]["balance_cny"], 88.5)
            self.assertIn("ACCOUNT_UNVERIFIED", status.json()["wake_blockers"])
            self.assertNotIn("wallet_query_tag", status.text)
            self.assertNotIn(raw_key, status.text)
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

    def test_arbitrary_bearer_token_rejected_on_all_four_endpoints(self) -> None:
        bad_hdrs = {"Origin": ORIGIN, "Authorization": "Bearer arbitrary-untrusted-token"}
        with patch.dict(os.environ, self._clean_env(), clear=True):
            r_get = self.hub.get("/api/v1/engine/settings/deepseek-quota", headers=bad_hdrs)
            self.assertIn(r_get.status_code, (401, 403))

            r_post = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": "sk-should-not-write-1234"},
                headers=bad_hdrs,
            )
            self.assertIn(r_post.status_code, (401, 403))
            self.assertFalse(self.hub_app.state.deepseek_key_file.exists())

            r_ref = self.hub.post("/api/v1/engine/settings/deepseek-quota/refresh", json={}, headers=bad_hdrs)
            self.assertIn(r_ref.status_code, (401, 403))

            r_del = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=bad_hdrs)
            self.assertIn(r_del.status_code, (401, 403))

            # Verified owner_token Bearer IS allowed
            ok_hdrs = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
            r_ok = self.hub.get("/api/v1/engine/settings/deepseek-quota", headers=ok_hdrs)
            self.assertEqual(r_ok.status_code, 200)

    def test_delete_revokes_stale_observation_preserving_gemini_and_blocks_budget_gate(self) -> None:
        srv, thr, _ = _start_fake_deepseek_server(
            lambda: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "66.00"}],
            }
        )
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"

        secret = self.hub_app.state.v1_engine.collector_secret
        obs_path = self.hub_app.state.v1_engine.quota_observations_path
        write_signed_gemini_observations(
            obs_path,
            five_hour_pct=90.0,
            weekly_pct=85.0,
            secret=secret,
            account_ref="antigravity:sibling-001",
            ttl_seconds=300.0,
        )

        sess = self._login_session("ds-settings-otp-0003")
        with patch.dict(os.environ, self._clean_env(), clear=True):
            p_res = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": "sk-sole-settings-key-1234"},
                headers=sess,
            )
            self.assertEqual(p_res.status_code, 200, p_res.text)
            self.assertTrue(self.hub_app.state.gate.preflight(assignee="deepseek", estimated_cost=0.05)["allow"])

            # Clear sole key -> must immediately revoke deepseek while keeping gemini snapshot intact
            del_res = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(del_res.status_code, 200, del_res.text)
            self.assertFalse(del_res.json()["configured"])

            q_groups = {g["id"]: g for g in self.hub.get("/api/hub/quotas", headers=sess).json()["groups"]}
            self.assertEqual(q_groups["gemini"]["status"], "snapshot")
            self.assertEqual(q_groups["deepseek"]["status"], "unknown")

            pool = self.hub.get("/api/v1/engine/pools/deepseek", headers=sess).json()
            self.assertEqual(pool["effective_availability"], "UNKNOWN")

            pref = self.hub_app.state.gate.preflight(assignee="deepseek", estimated_cost=0.05)
            self.assertFalse(pref["allow"])
            self.assertEqual(pref["code"], "QUOTA_UNKNOWN")

            r_ref = self.hub.post("/api/v1/engine/settings/deepseek-quota/refresh", json={}, headers=sess)
            self.assertEqual(r_ref.status_code, 409)
            self.assertEqual(r_ref.json()["code"], "DEEPSEEK_KEY_MISSING")

    def test_delete_with_env_fallback_reverifies_env_key_instead_of_reusing_old_cache(self) -> None:
        settings_key = "sk-settings-key-1111"
        env_key = "sk-env-fallback-9999"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                auth = self.headers.get("Authorization") or ""
                if auth == f"Bearer {settings_key}":
                    body = {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "88.00"}]}
                elif auth == f"Bearer {env_key}":
                    body = {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "42.00"}]}
                else:
                    body = {"is_available": False, "balance_infos": []}
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"

        sess = self._login_session("ds-settings-otp-0004")
        with patch.dict(os.environ, {**self._clean_env(), "DEEPSEEK_API_KEY": env_key}, clear=True):
            p_res = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": settings_key},
                headers=sess,
            )
            self.assertEqual(p_res.status_code, 200)
            self.assertEqual(p_res.json()["collect"]["target_total"], "88.00")

            del_res = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(del_res.status_code, 200, del_res.text)
            ddata = del_res.json()
            self.assertTrue(ddata["configured"])
            self.assertEqual(ddata["source"], "env")
            self.assertEqual(ddata["masked_key"], "sk-••••9999")
            self.assertEqual(ddata["collect"]["target_total"], "42.00")

            q_ds = next(g for g in self.hub.get("/api/hub/quotas", headers=sess).json()["groups"] if g["id"] == "deepseek")
            self.assertEqual(q_ds["status"], "snapshot")
            self.assertEqual(q_ds["metrics"][0]["value"], 42.0)

    def test_inflight_refresh_blocked_by_delete_never_writes_stale_balance(self) -> None:
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        block_on_refresh = [False]

        def _payload_fn():
            if block_on_refresh[0]:
                fetch_started.set()
                release_fetch.wait(timeout=5.0)
                return {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "999.00"}]}
            return {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "55.00"}]}

        srv, thr, _ = _start_fake_deepseek_server(_payload_fn)
        self.addCleanup(release_fetch.set)
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"

        sess = self._login_session("ds-settings-otp-0005")
        with patch.dict(os.environ, self._clean_env(), clear=True):
            p_res = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": "sk-race-test-key-1234"},
                headers=sess,
            )
            self.assertEqual(p_res.status_code, 200)

            block_on_refresh[0] = True
            refresh_result: list = []

            def _do_refresh() -> None:
                refresh_result.append(
                    self.hub.post("/api/v1/engine/settings/deepseek-quota/refresh", json={}, headers=sess)
                )

            t_ref = threading.Thread(target=_do_refresh)
            t_ref.start()
            self.assertTrue(fetch_started.wait(timeout=5.0))

            # Delete key while refresh HTTP fetch is mid-flight
            del_res = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(del_res.status_code, 200, del_res.text)

            release_fetch.set()
            t_ref.join(timeout=5.0)
            self.assertFalse(t_ref.is_alive())
            self.assertEqual(len(refresh_result), 1)
            self.assertEqual(refresh_result[0].status_code, 409, refresh_result[0].text)
            self.assertEqual(refresh_result[0].json()["code"], "CREDENTIAL_CHANGED_IN_FLIGHT")

            # Both V1ControlEngine and /api/hub/quotas MUST remain fail-closed UNKNOWN
            pool = self.hub.get("/api/v1/engine/pools/deepseek", headers=sess).json()
            self.assertEqual(pool["effective_availability"], "UNKNOWN")
            q_ds = next(g for g in self.hub.get("/api/hub/quotas", headers=sess).json()["groups"] if g["id"] == "deepseek")
            self.assertEqual(q_ds["status"], "unknown")

    def test_delete_revoke_failure_preserves_key_and_returns_503_retryable(self) -> None:
        srv, thr, _ = _start_fake_deepseek_server(
            lambda: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "77.00"}],
            }
        )
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"

        sess = self._login_session("ds-settings-otp-0006")
        orig_key = "sk-orig-delete-fail-1234"
        with patch.dict(os.environ, self._clean_env(), clear=True):
            p_res = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": orig_key},
                headers=sess,
            )
            self.assertEqual(p_res.status_code, 200, p_res.text)
            self.assertEqual(p_res.json()["sync"]["pool"]["effective_availability"], "AVAILABLE")

            with patch(
                "meowteam.v1.hub_routes.update_signed_pool_observation",
                side_effect=PermissionError("simulated lock/replace failure"),
            ):
                del_fail = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(del_fail.status_code, 503, del_fail.text)
            self.assertEqual(del_fail.json()["code"], "QUOTA_REVOKE_FAILED")
            self.assertNotIn(orig_key, del_fail.text)

            # Original key is still preserved
            g_after_fail = self.hub.get("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(g_after_fail.status_code, 200)
            self.assertTrue(g_after_fail.json()["configured"])
            self.assertEqual(self.hub_app.state.deepseek_key_file.read_text(encoding="utf-8"), orig_key)

            # Retry DELETE cleanly succeeds and transitions both engine & /api/hub/quotas to UNKNOWN
            del_ok = self.hub.delete("/api/v1/engine/settings/deepseek-quota", headers=sess)
            self.assertEqual(del_ok.status_code, 200, del_ok.text)
            self.assertFalse(del_ok.json()["configured"])
            self.assertFalse(self.hub_app.state.deepseek_key_file.exists())

            pool = self.hub.get("/api/v1/engine/pools/deepseek", headers=sess).json()
            self.assertEqual(pool["effective_availability"], "UNKNOWN")
            q_ds = next(g for g in self.hub.get("/api/hub/quotas", headers=sess).json()["groups"] if g["id"] == "deepseek")
            self.assertEqual(q_ds["status"], "unknown")

    def test_save_revoke_failure_preserves_original_key_and_returns_503_retryable(self) -> None:
        srv, thr, _ = _start_fake_deepseek_server(
            lambda: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "60.00"}],
            }
        )
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.hub_app.state.deepseek_balance_url = f"http://127.0.0.1:{srv.server_address[1]}/user/balance"

        sess = self._login_session("ds-settings-otp-0007")
        orig_key = "sk-orig-key-preserve-1111"
        new_key = "sk-new-key-rejected-2222"
        with patch.dict(os.environ, self._clean_env(), clear=True):
            p_orig = self.hub.post(
                "/api/v1/engine/settings/deepseek-quota",
                json={"api_key": orig_key},
                headers=sess,
            )
            self.assertEqual(p_orig.status_code, 200, p_orig.text)
            self.assertEqual(p_orig.json()["sync"]["pool"]["effective_availability"], "AVAILABLE")

            with patch(
                "meowteam.v1.hub_routes.update_signed_pool_observation",
                side_effect=PermissionError("simulated replace failure"),
            ):
                p_fail = self.hub.post(
                    "/api/v1/engine/settings/deepseek-quota",
                    json={"api_key": new_key},
                    headers=sess,
                )
            self.assertEqual(p_fail.status_code, 503, p_fail.text)
            self.assertEqual(p_fail.json()["code"], "QUOTA_REVOKE_FAILED")
            self.assertNotIn(new_key, p_fail.text)
            self.assertNotIn(orig_key, p_fail.text)

            # Original key file must remain untouched
            self.assertEqual(self.hub_app.state.deepseek_key_file.read_text(encoding="utf-8"), orig_key)


if __name__ == "__main__":
    unittest.main()
