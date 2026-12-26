from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.budget import BudgetGate
from meowteam.quota_center import read_quota_center, write_signed_observations
from meowteam.v1.codex_quota import _account_ref, collect_codex_observation, normalize_codex_windows
from meowteam.v1.engine import V1ControlEngine

SECRET = b"quota-test-only"


class QuotaAccountTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))) / "quota.json"
        self.now = datetime.now(timezone.utc)

    def windows(self):
        reset = int(self.now.timestamp()) + 300
        return {"rateLimits": {"limitId": "codex",
                 "primary": {"windowDurationMins": 300, "usedPercent": 45, "resetsAt": reset},
                 "secondary": {"windowDurationMins": 10080, "usedPercent": 24, "resetsAt": reset}}}

    def group(self, pool, expected, now=None):
        return next(g for g in read_quota_center(self.path, collector_secret=SECRET,
                    expected_pool_accounts=expected, now=now or self.now)["groups"] if g["id"] == pool)

    def test_only_codex_bucket_windows_and_actual_resets(self):
        row = normalize_codex_windows(self.windows(), "fixture-codex", self.now)
        self.assertEqual((row["five_hour_pct"], row["weekly_pct"]), (55, 76))
        write_signed_observations(self.path, {"work_codex": row}, SECRET)
        expected = {"work_codex": "fixture-codex"}
        group = self.group("work_codex", expected)
        self.assertEqual(group["status"], "snapshot")
        self.assertTrue(all(m["reset_at"] for m in group["metrics"]))
        self.assertEqual(self.group("work_codex", {}, self.now)["status"], "unknown")
        self.assertEqual(self.group("work_codex", expected, self.now + timedelta(seconds=121))["status"], "historical")
        bad = self.windows()
        del bad["rateLimits"]["secondary"]
        with self.assertRaises(ValueError):
            normalize_codex_windows(bad, "fixture-codex", self.now)
        bad = self.windows()
        bad["rateLimits"]["limitId"] = "other"
        with self.assertRaises(ValueError):
            normalize_codex_windows(bad, "fixture-codex", self.now)

    def test_account_switch_and_rpc_failure_replace_previous_snapshot(self):
        def account(email):
            return _account_ref({"account": {"type": "chatgpt", "email": email}}, SECRET)
        owner = account("one@example.invalid")
        second = account("two@example.invalid")
        self.assertNotEqual(owner, second)
        self.assertNotIn("example", owner)
        for side_effect in (
            lambda _: normalize_codex_windows(self.windows(), second, self.now),
            TimeoutError("fixture timeout"),
        ):
            old = normalize_codex_windows(self.windows(), owner, self.now)
            write_signed_observations(self.path, {"work_codex": old}, SECRET)
            with patch("meowteam.v1.codex_quota.read_codex_quota", side_effect=side_effect):
                row = collect_codex_observation(self.path, secret=SECRET, expected_account_ref=owner)
            self.assertEqual(row["error"], "codex_quota_unavailable")
            self.assertEqual(self.group("work_codex", {"work_codex": owner})["status"], "unknown")

    def test_shared_pool_one_reservation_and_stale_or_wrong_account_denied(self):
        def ag(pool):
            reset = (self.now + timedelta(minutes=10)).isoformat()
            return {"source": "collector:antigravity_usage", "account_ref": "fixture-agy",
                    "identity_basis": "antigravity_local_account", "checked_at": self.now.isoformat(),
                    "five_hour_pct": 20, "weekly_pct": 50, "five_hour_reset_at": reset, "weekly_reset_at": reset,
                    "pool_id": pool, "provider": "google_ai_pro", "client_app": "antigravity"}
        shared = "antigravity_claude_gpt"
        write_signed_observations(self.path, {shared: ag(shared), "gemini": ag("gemini")}, SECRET)
        clock = [self.now.timestamp() + 1]
        gate = self.enterContext(_budget(self.path, clock, {shared: "fixture-agy", "gemini": "wrong"}))
        gate.register_account_binding(assignee="gpt", pool=shared, account_id="fixture-agy")
        gate.register_approval(assignee="claude")
        self.assertTrue(gate.reserve(assignee="claude", execution_id="shared")["allow"])
        self.assertEqual(gate.reserve(assignee="gpt", execution_id="shared")["code"], "CONFLICT")
        self.assertEqual(gate.preflight(assignee="gemini-neon")["code"], "QUOTA_UNKNOWN")
        engine = V1ControlEngine(self.path.with_name("v1.sqlite3"), quota_observations_path=self.path,
                                 collector_secret=SECRET, expected_pool_accounts={shared: "fixture-agy"},
                                 require_attested_quota=True)
        self.addCleanup(engine.close)
        self.assertTrue(engine.sync_pool_from_observations("claude")["synced"])
        self.assertEqual(engine.get_pool_state("claude", auto_sync=False)["effective_availability"], "LOW")
        clock[0] += 610
        self.assertEqual(gate.preflight(assignee="gpt")["code"], "QUOTA_STALE")

    def test_attested_cooldown_cannot_renew_its_source_snapshot(self):
        clock = [self.now.timestamp()]
        reset = (self.now + timedelta(minutes=5)).isoformat()
        expected = {"gemini": "fixture-agy"}
        row = {"source": "collector:antigravity_usage", "account_ref": expected["gemini"],
               "identity_basis": "antigravity_local_account", "checked_at": self.now.isoformat(),
               "pool_id": "gemini", "provider": "google_ai_pro", "client_app": "antigravity",
               "five_hour_pct": 40, "weekly_pct": 50, "five_hour_reset_at": reset,
               "weekly_reset_at": reset, "ttl_seconds": 15, "cooldown_until": reset}
        write_signed_observations(self.path, {"gemini": row}, SECRET)
        engine = V1ControlEngine(self.path.with_name("v1.sqlite3"), clock=lambda: clock[0],
                                 quota_observations_path=self.path, collector_secret=SECRET,
                                 expected_pool_accounts=expected, require_attested_quota=True)
        self.addCleanup(engine.close)
        snap = engine.sync_pool_from_observations("gemini")["pool"]
        self.assertEqual(snap["effective_availability"], "COOLDOWN")
        self.assertAlmostEqual(snap["expires_at"], clock[0] + 15)
        clock[0] += 15
        expired = engine.sync_pool_from_observations("gemini")
        self.assertFalse(expired["synced"])
        self.assertEqual(expired["code"], "QUOTA_EXPIRED")
        self.assertEqual(expired["pool"]["effective_availability"], "UNKNOWN")

    def test_workbench_never_substitutes_signed_snapshot_for_missing_client(self):
        from meowteam.unified import build_hub

        row = normalize_codex_windows(self.windows(), "fixture-codex", self.now)
        write_signed_observations(self.path, {"work_codex": row}, SECRET)
        status_path = self.path.parent / "hub"
        app = build_hub((), state_dir=status_path, require_default_leader=False,
                        collector_secret=SECRET, v1_quota_observations_path=self.path,
                        v1_expected_pool_accounts={"work_codex": "fixture-codex"},
                        require_attested_quota=True)
        otp = "fixture-codex-refresh-otp"
        otp_path = status_path / "bootstrap" / (hashlib.sha256(otp.encode()).hexdigest() + ".json")
        otp_path.write_text(json.dumps({"role": "leader", "expires_at": time.time() + 30}), encoding="utf-8")
        origin = "http://127.0.0.1:8770"

        with TestClient(app, base_url=origin) as client:
            login = client.post("/api/hub/session/exchange", json={"code": otp}, headers={"Origin": origin})
            self.assertEqual(login.status_code, 200, login.text)
            response = client.get("/api/hub/quotas")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["readings"], {})
            self.assertNotIn("groups", response.json())
            self.assertEqual(app.state.v1_engine.list_tasks(), [])
            self.assertEqual(app.state.gate.list_active_reservations(), [])

    def test_formal_hub_startup_does_not_enable_unpinned_accounts(self):
        from meowteam.unified import main

        with patch.dict("os.environ", {}, clear=True), patch("meowteam.unified.build_hub") as build, patch("uvicorn.run"):
            main()
        self.assertIs(build.call_args.kwargs["require_attested_quota"], True)
        self.assertEqual(build.call_args.kwargs["v1_expected_pool_accounts"], {})

    def test_wallet_hmac_and_manual_cached_pool_cannot_prove_task_identity(self):
        row = {"source": "collector:deepseek_wallet", "account_ref": "wallet-label",
               "checked_at": self.now.isoformat(), "balance_cny": 10, "is_available": True}
        write_signed_observations(self.path, {"deepseek": row}, SECRET)
        self.assertEqual(self.group("deepseek", {"deepseek": "wallet-label"})["status"], "unknown")
        engine = V1ControlEngine(self.path.with_name("v1.sqlite3"), quota_observations_path=self.path,
                                 collector_secret=SECRET, expected_pool_accounts={"deepseek": "wallet-label"},
                                 require_attested_quota=True)
        self.addCleanup(engine.close)
        engine.set_pool_state(pool_id="deepseek", availability="AVAILABLE")
        self.assertEqual(engine.get_pool_state("deepseek", auto_sync=False)["effective_availability"], "UNKNOWN")


@contextmanager
def _budget(path, clock, expected):
    gate = BudgetGate(path.with_name("budget.sqlite3"), path, clock=lambda: clock[0],
                      collector_secret=SECRET, expected_pool_accounts=expected,
                      config={"daily_cap": {"antigravity_claude_gpt": 10}})
    try:
        yield gate
    finally:
        gate.close()
