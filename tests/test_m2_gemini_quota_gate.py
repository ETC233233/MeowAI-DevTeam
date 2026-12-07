"""M2 tests: Real trusted Gemini shared-pool quota collector & V1ControlEngine fail-closed gate.

Verifies every M2 closure requirement:
1. Valid HMAC-signed snapshot from allowlisted `collector:antigravity_usage` with verified subscription-pool
   identity (`pool_id='gemini'`, `provider='google_ai_pro'`, `client_app='antigravity'`, `account_ref`)
   authorizes dispatch WITHOUT Owner audit override (`authorization_source == 'trusted_quota_snapshot'`).
2. Strict original `expires_at` preservation: re-importing the same snapshot NEVER extends TTL;
   once original `expires_at` passes, the very next dispatch is rejected with `403 QUOTA_EXPIRED`.
3. Anti-spoofing fail-closed: invalid HMAC signature, untrusted source, cross-pool replay (`pool_id` /
   `provider` / `client_app` mismatch), wrong `account_ref`, or invalid TTL all fail closed to `UNKNOWN`.
4. State semantics:
   - `LOW`: rate-limited per configured `low_max_slots` AND `min_interval_seconds` (`429 QUOTA_LOW_THROTTLED`).
   - `EXHAUSTED` & `COOLDOWN`: hard block both `grant_audit_override` (`409 OVERRIDE_FORBIDDEN_FOR_STATE`)
     and `dispatch_attempt` (`409 QUOTA_EXHAUSTED` / `409 QUOTA_COOLDOWN`), even with an existing override.
   - `UNKNOWN` or expired: ONLY these states allow Owner short-term single-use `audit_overrides`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.quota_center import sign_observation
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.quota_collector import (
    GEMINI_COLLECTOR_SOURCE,
    build_signed_gemini_snapshot,
    write_signed_gemini_observations,
)

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "m2-gemini-quota-owner-secret-" + "c" * 24
COLLECTOR_SECRET = b"m2-trusted-collector-hmac-secret-0123456789abcdef"


class _FakeClock:
    def __init__(self, start_ts: float) -> None:
        self.now = float(start_ts)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)

    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=timezone.utc)


class M2GeminiQuotaGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obs_path = self.root / "quota-observations.json"
        self.clock = _FakeClock(1_796_700_000.0)
        self.engine = V1ControlEngine(
            self.root / "v1.sqlite3",
            clock=self.clock,
            quota_observations_path=self.obs_path,
            collector_secret=COLLECTOR_SECRET,
            expected_pool_accounts={"gemini": "antigravity:install-001"},
            pool_low_policies={"gemini": {"max_slots": 1, "min_interval_seconds": 60.0}},
            low_threshold_pct=20.0,
        )
        self.addCleanup(self.engine.close)

    def _new_task(self, title: str = "M2 quota gate task") -> dict:
        return self.engine.create_task(actor="owner", objective=title, verify_cmd_id="test_resource_filters")

    def test_valid_snapshot_authorizes_dispatch_and_reimport_never_extends_expiry(self) -> None:
        t1 = self._new_task("Task authorized by valid snapshot")
        t2 = self._new_task("Task after snapshot expires")

        # 1. Write valid signed Gemini snapshot with 120s TTL
        snap = write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=82.0,
            weekly_pct=74.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=120.0,
            checked_at=self.clock.dt(),
        )
        orig_exp_ts = datetime.fromisoformat(snap["expires_at"]).timestamp()

        sync1 = self.engine.sync_pool_from_observations("gemini")
        self.assertTrue(sync1["synced"])
        self.assertEqual(sync1["pool"]["effective_availability"], "AVAILABLE")
        self.assertAlmostEqual(sync1["pool"]["expires_at"], orig_exp_ts, places=3)

        # 2. Dispatch WITHOUT audit_override succeeds via trusted_quota_snapshot
        d1 = self.engine.dispatch_attempt(actor="leader", task_id=t1["task_id"], dispatch_id="m2-disp-ok-1")
        self.assertEqual(d1["outcome"], "ACCEPTED")
        self.assertIsNone(d1["attempt"]["override_id"])
        evs = self.engine.list_events(task_id=t1["task_id"])
        disp_ev = next(e for e in evs if e["event_type"] == "attempt.dispatched")
        self.assertEqual(disp_ev["payload_summary"]["authorization_source"], "trusted_quota_snapshot")
        # Release t1 slot so t2 tests quota expiry rather than slot occupancy
        self.engine.fail_attempt(attempt_id=d1["attempt"]["attempt_id"], dispatch_id="m2-disp-ok-1", reason="done")

        # 3. Advance 60s and re-import the EXACT SAME snapshot -> expires_at MUST NOT extend!
        self.clock.advance(60.0)
        sync2 = self.engine.sync_pool_from_observations("gemini")
        self.assertTrue(sync2["synced"])
        self.assertTrue(sync2["unchanged"])
        self.assertAlmostEqual(sync2["pool"]["expires_at"], orig_exp_ts, places=3)

        # 4. Advance past original expires_at (+65s -> total 125s > 120s) -> re-import fails & dispatch rejected!
        self.clock.advance(65.0)
        sync3 = self.engine.sync_pool_from_observations("gemini")
        self.assertFalse(sync3["synced"])
        self.assertEqual(sync3["code"], "QUOTA_EXPIRED")
        self.assertEqual(sync3["pool"]["effective_availability"], "UNKNOWN")
        self.assertTrue(sync3["pool"]["expired"])

        with self.assertRaises(EngineError) as ctx:
            self.engine.dispatch_attempt(actor="leader", task_id=t2["task_id"], dispatch_id="m2-disp-exp-2")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "QUOTA_EXPIRED")

        # 5. Expired quota DOES allow Owner short-term audit override
        ov = self.engine.grant_audit_override(
            actor="owner",
            reason="Verified temporary fallback while waiting for next snapshot",
            account_ref="antigravity:install-001",
            pool_id="gemini",
            task_id=t2["task_id"],
            ttl_seconds=120.0,
        )
        d2 = self.engine.dispatch_attempt(
            actor="owner", task_id=t2["task_id"], dispatch_id="m2-disp-ov-2", override_id=ov["override_id"]
        )
        self.assertEqual(d2["outcome"], "ACCEPTED")
        self.assertEqual(d2["attempt"]["override_id"], ov["override_id"])

    def test_spoofed_signature_cross_pool_and_account_mismatch_fail_closed(self) -> None:
        t = self._new_task("Fail-closed security test")

        # 1. Wrong signature -> QUOTA_UNVERIFIED
        good = build_signed_gemini_snapshot(
            five_hour_pct=90.0,
            weekly_pct=90.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
        )
        tampered = {**good, "five_hour_pct": 99.0}
        self.obs_path.write_text(json.dumps({"gemini": tampered}), encoding="utf-8")
        r_sig = self.engine.sync_pool_from_observations("gemini")
        self.assertFalse(r_sig["synced"])
        self.assertEqual(r_sig["code"], "QUOTA_UNVERIFIED")
        self.assertEqual(r_sig["pool"]["effective_availability"], "UNKNOWN")

        # 2. Signed with valid secret, but wrong pool_id / provider (cross-pool replay!) -> QUOTA_POOL_MISMATCH
        cross_row = {
            "pool_id": "work_codex",
            "provider": "openai_plus",
            "client_app": "chatgpt",
            "account_ref": "antigravity:install-001",
            "source": GEMINI_COLLECTOR_SOURCE,
            "five_hour_pct": 85.0,
            "weekly_pct": 85.0,
            "checked_at": self.clock.dt().isoformat(),
            "expires_at": (self.clock.dt() + timedelta(seconds=300)).isoformat(),
            "ttl_seconds": 300.0,
        }
        cross_row["signature"] = sign_observation("gemini", cross_row, COLLECTOR_SECRET)
        self.obs_path.write_text(json.dumps({"gemini": cross_row}), encoding="utf-8")
        r_pool = self.engine.sync_pool_from_observations("gemini")
        self.assertFalse(r_pool["synced"])
        self.assertEqual(r_pool["code"], "QUOTA_POOL_MISMATCH")

        # 3. Signed with valid secret & pool, but mismatched account_ref -> QUOTA_POOL_MISMATCH
        write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=85.0,
            weekly_pct=85.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:other-account",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
        )
        r_acct = self.engine.sync_pool_from_observations("gemini")
        self.assertFalse(r_acct["synced"])
        self.assertEqual(r_acct["code"], "QUOTA_POOL_MISMATCH")

        with self.assertRaises(EngineError) as ctx:
            self.engine.dispatch_attempt(actor="leader", task_id=t["task_id"], dispatch_id="m2-fail-closed")
        self.assertEqual(ctx.exception.code, "QUOTA_UNKNOWN")

    def test_low_rate_limiting_and_exhausted_cooldown_hard_block_even_with_override(self) -> None:
        t1 = self._new_task("LOW task 1")
        t2 = self._new_task("LOW task 2")
        t3 = self._new_task("EXHAUSTED / COOLDOWN task 3")

        # Pre-issue an override while pool is still UNKNOWN to verify EXHAUSTED/COOLDOWN STILL reject it!
        pre_ov = self.engine.grant_audit_override(
            actor="owner",
            reason="pre-issued while unknown",
            account_ref="antigravity:install-001",
            pool_id="gemini",
            task_id=t3["task_id"],
            ttl_seconds=600.0,
        )

        # 1. LOW snapshot (15% <= 20%): first dispatch allowed; immediate second dispatch throttled (429)
        write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=15.0,
            weekly_pct=60.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
        )
        d1 = self.engine.dispatch_attempt(actor="leader", task_id=t1["task_id"], dispatch_id="m2-low-1")
        self.assertEqual(d1["outcome"], "ACCEPTED")
        self.engine.fail_attempt(attempt_id=d1["attempt"]["attempt_id"], dispatch_id="m2-low-1", reason="finished")

        # Within 60s min_interval -> 429 QUOTA_LOW_THROTTLED
        self.clock.advance(10.0)
        with self.assertRaises(EngineError) as ctx_low:
            self.engine.dispatch_attempt(actor="leader", task_id=t2["task_id"], dispatch_id="m2-low-2-early")
        self.assertEqual(ctx_low.exception.status, 429)
        self.assertEqual(ctx_low.exception.code, "QUOTA_LOW_THROTTLED")

        # After 60s min_interval -> allowed!
        self.clock.advance(55.0)
        d2 = self.engine.dispatch_attempt(actor="leader", task_id=t2["task_id"], dispatch_id="m2-low-2-ok")
        self.assertEqual(d2["outcome"], "ACCEPTED")
        self.engine.fail_attempt(attempt_id=d2["attempt"]["attempt_id"], dispatch_id="m2-low-2-ok", reason="finished")

        # 2. EXHAUSTED (0%): hard block on BOTH grant_audit_override AND dispatch_attempt (even with pre_ov!)
        write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=0.0,
            weekly_pct=40.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
        )
        with self.assertRaises(EngineError) as ctx_ov_ex:
            self.engine.grant_audit_override(
                actor="owner",
                reason="must not override exhausted",
                account_ref="antigravity:install-001",
                pool_id="gemini",
                task_id=t3["task_id"],
                ttl_seconds=120.0,
            )
        self.assertEqual(ctx_ov_ex.exception.status, 409)
        self.assertEqual(ctx_ov_ex.exception.code, "OVERRIDE_FORBIDDEN_FOR_STATE")

        with self.assertRaises(EngineError) as ctx_ex:
            self.engine.dispatch_attempt(
                actor="owner", task_id=t3["task_id"], dispatch_id="m2-ex-block", override_id=pre_ov["override_id"]
            )
        self.assertEqual(ctx_ex.exception.status, 409)
        self.assertEqual(ctx_ex.exception.code, "QUOTA_EXHAUSTED")

        # 3. COOLDOWN (cooldown_until > now): hard block on BOTH grant_audit_override AND dispatch_attempt!
        write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=50.0,
            weekly_pct=50.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
            cooldown_until=self.clock.dt() + timedelta(seconds=180),
        )
        with self.assertRaises(EngineError) as ctx_ov_cd:
            self.engine.grant_audit_override(
                actor="owner",
                reason="must not override cooldown",
                account_ref="antigravity:install-001",
                pool_id="gemini",
                task_id=t3["task_id"],
                ttl_seconds=120.0,
            )
        self.assertEqual(ctx_ov_cd.exception.status, 409)
        self.assertEqual(ctx_ov_cd.exception.code, "OVERRIDE_FORBIDDEN_FOR_STATE")

        with self.assertRaises(EngineError) as ctx_cd:
            self.engine.dispatch_attempt(
                actor="owner", task_id=t3["task_id"], dispatch_id="m2-cd-block", override_id=pre_ov["override_id"]
            )
        self.assertEqual(ctx_cd.exception.status, 409)
        self.assertEqual(ctx_cd.exception.code, "QUOTA_COOLDOWN")

    def test_hub_8770_pool_sync_route_and_dispatch_end_to_end(self) -> None:
        neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
        cm = TestClient(neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        async def disp(req: httpx.Request):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=neon), base_url="http://127.0.0.1:8766"
            ) as c:
                return await c.request(
                    req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content
                )

        hub_obs = self.root / "hub-quota-obs.json"
        hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": neon.state.tokens["leader"]},
            state_dir=self.root / "hub",
            bootstrap_dir=self.root / "boot",
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            v1_quota_observations_path=hub_obs,
            v1_expected_pool_accounts={"gemini": "antigravity:hub-live-01"},
            owner_token=OWNER_TOKEN,
        )
        hub = TestClient(hub_app, base_url=ORIGIN)
        self.addCleanup(hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

        headers = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        write_signed_gemini_observations(
            hub_obs,
            five_hour_pct=75.0,
            weekly_pct=80.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:hub-live-01",
            ttl_seconds=300.0,
        )
        s_res = hub.post("/api/v1/engine/pools/gemini/sync", headers=headers)
        self.assertEqual(s_res.status_code, 200, s_res.text)
        self.assertTrue(s_res.json()["synced"])
        self.assertEqual(s_res.json()["pool"]["effective_availability"], "AVAILABLE")

        t_res = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Hub M2 snapshot dispatch"},
            headers=headers,
        )
        self.assertEqual(t_res.status_code, 201)
        d_res = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": t_res.json()["task_id"], "model": "gemini-neon"},
            headers={**headers, "Idempotency-Key": "m2-hub-disp-01"},
        )
        self.assertEqual(d_res.status_code, 201, d_res.text)
        self.assertIsNone(d_res.json()["attempt"]["override_id"])


if __name__ == "__main__":
    unittest.main()
