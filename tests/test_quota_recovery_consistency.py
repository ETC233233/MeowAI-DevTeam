"""Synthetic account/pool evidence; no live provider or credentials."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from meowteam.budget import BudgetGate
from meowteam.quota_center import MAX_AGE_SECONDS, sign_observation, update_signed_pool_observations, write_signed_observations
from meowteam.v1.quota_collector import collect_and_write_deepseek_observation, validate_pool_snapshot_row

SECRET = b"offline-fixture-collector"
POOL = "gemini"


class QuotaRecoveryConsistencyTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.obs = self.root / "obs.json"
        self.initial = datetime(2026, 12, 26, tzinfo=timezone.utc)
        self.now = self.initial + timedelta(seconds=20)
        self.account = "fixture-account"

    def row(self, at=None, **changes):
        at = at or self.initial
        reset = (at + timedelta(minutes=10)).isoformat()
        return {"source": "collector:antigravity_usage", "pool_id": POOL,
                "provider": "google_ai_pro", "client_app": "antigravity",
                "account_ref": self.account, "identity_basis": "antigravity_local_account",
                "checked_at": at.isoformat(), "ttl_seconds": 120,
                "five_hour_pct": 50, "weekly_pct": 40,
                "five_hour_reset_at": reset, "weekly_reset_at": reset, **changes}

    def gate(self, *, secret=SECRET, account=None, pool=POOL):
        gate = BudgetGate(self.root / "budget.sqlite3", self.obs, clock=lambda: self.now.timestamp(),
                          collector_secret=secret, expected_pool_accounts={pool: account or self.account})
        self.addCleanup(gate.close)
        return gate

    def verdict(self, row):
        return validate_pool_snapshot_row(pool_id=POOL, row=row, collector_secret=SECRET,
                                          now_ts=self.now.timestamp(), expected_account_ref=self.account,
                                          require_attested_identity=True)

    def test_formal_budget_and_v1_require_same_signed_pool_context_and_valid_expiry(self):
        gate = self.gate()
        for changes in ({"pool_id": "antigravity_claude_gpt"}, {"provider": "other-provider"},
                        {"client_app": "other-client"}, {"expires_at":
                         (self.initial + timedelta(seconds=MAX_AGE_SECONDS+1)).isoformat()},
                        {"error": "native client unavailable"},
                        {"checked_at": (self.now+timedelta(seconds=1)).isoformat()}):
            with self.subTest(changes=changes):
                row = self.row(**changes)
                write_signed_observations(self.obs, {POOL: row}, SECRET)
                self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
                self.assertFalse(self.verdict({**row, "signature":sign_observation(POOL,row,SECRET)})["ok"])
        write_signed_observations(self.obs, {POOL:self.row(self.initial+timedelta(seconds=1))}, SECRET)
        self.assertTrue(gate.preflight(assignee="gemini-neon")["allow"])

    def test_late_collector_sample_cannot_restore_exhausted_shared_pool(self):
        newer = self.row(self.initial + timedelta(seconds=10), five_hour_pct=0)
        update_signed_pool_observations(self.obs, {POOL:newer}, SECRET)
        before = self.obs.read_bytes()
        with self.assertRaises(ValueError):
            update_signed_pool_observations(self.obs, {POOL:self.row()}, SECRET)
        self.assertEqual(self.obs.read_bytes(), before)
        self.assertEqual(self.gate().preflight(assignee="gemini-neon")["code"], "QUOTA_EXHAUSTED")

    def test_late_wallet_fetch_returns_structured_stale_receipt_without_overwriting(self):
        end_row = {}
        def payload(value, available=True):
            return {"is_available":available,"balance_infos":[{"currency":"CNY","total_balance":value}]}
        def delayed_fetch(*args, **kwargs):
            # Another read finishes while the original provider read waits.
            result = collect_and_write_deepseek_observation(self.obs,api_key="fixture-new",
                secret=SECRET,checked_at=self.initial+timedelta(seconds=10),
                fetcher=lambda *a,**kw: payload("0",False))
            self.assertTrue(result["persisted"])
            end_row.update(result["row"])
            return payload("100")
        result = collect_and_write_deepseek_observation(self.obs,api_key="fixture-old",
            secret=SECRET,checked_at=self.initial,fetcher=delayed_fetch)
        self.assertEqual(result["code"],"QUOTA_STALE")
        self.assertFalse(result["persisted"])
        self.assertFalse(result["ok"])
        import json
        self.assertEqual(json.loads(self.obs.read_text())["deepseek"],end_row)

    def test_older_still_fresh_snapshot_after_restart_cannot_restore_spend(self):
        gate = self.gate()
        newer = self.row(self.initial + timedelta(seconds=10), weekly_pct=0)
        write_signed_observations(self.obs, {POOL:newer}, SECRET)
        self.assertEqual(gate.preflight(assignee="gemini-neon")["code"], "QUOTA_EXHAUSTED")
        gate.close()
        # Restore an earlier signed copy as if a stale external cache or
        # pre-restart write was imported. HMAC and nominal TTL still verify.
        write_signed_observations(self.obs, {POOL:self.row()}, SECRET)
        restarted = self.gate()
        self.assertEqual(restarted.preflight(assignee="gemini-hydrogen")["code"], "QUOTA_STALE")
        write_signed_observations(self.obs, {POOL:self.row(self.initial+timedelta(seconds=15))}, SECRET)
        self.assertTrue(restarted.preflight(assignee="gemini-hydrogen")["allow"])

    def test_newer_authenticated_failure_fences_old_positive_after_restart(self):
        gate = self.gate()
        negative = self.row(self.initial+timedelta(seconds=10), error="native client unavailable")
        del negative["weekly_pct"]
        write_signed_observations(self.obs, {POOL:negative}, SECRET)
        self.assertEqual(gate.preflight(assignee="gemini-neon")["code"],"QUOTA_UNKNOWN")
        gate.close()
        write_signed_observations(self.obs, {POOL:self.row()}, SECRET)
        self.assertEqual(self.gate().preflight(assignee="gemini-neon")["code"],"QUOTA_STALE")

    def test_rotation_fences_unconsumed_claim_and_preserves_original_release_proof(self):
        key2 = b"offline-replacement-key"
        pool = "deepseek"
        account2 = "replacement-account"
        def balance(secret, at, account, amount):
            row = {"source":"collector:deepseek_wallet", "pool_id":pool, "provider":"deepseek_api",
                   "client_app":"deepseek_harness", "account_ref":account, "identity_basis":"harness_profile",
                   "checked_at":at.isoformat(), "balance_cny":amount, "is_available":True, "ttl_seconds":120}
            write_signed_observations(self.obs,{pool:row},secret)

        balance(SECRET,self.initial,self.account,10)
        first = self.gate(pool=pool)
        original = dict(execution_id="offline-original",model="deepseek-flash",launch_digest="a"*64)
        pending = {**original,"execution_id":"offline-unconsumed","launch_digest":"b"*64}
        held = first.reserve(assignee=pool,estimated_cost=1,**original)
        self.assertTrue(held["allow"])
        rid = held["reservation_id"]
        claim = first.consume_launch(rid,**original)
        self.assertTrue(claim["allow"])
        unclaimed = first.reserve(assignee=pool,estimated_cost=1,**pending)["reservation_id"]
        first.close()

        # New trust key alone cannot activate the previous launch receipt.
        second = self.gate(secret=key2,pool=pool)
        self.assertFalse(second.preflight(assignee=pool)["allow"])
        balance(key2,self.initial+timedelta(seconds=5),self.account,10)
        self.assertEqual(second.consume_launch(unclaimed,**pending)["code"], "CONFLICT")
        self.assertTrue(second.release(unclaimed)["released"])
        second.close()

        # New account with positive wallet balance cannot erase old consumed
        # escrow. Its original receipt (not the new key) is required to release.
        third = self.gate(secret=key2,pool=pool,account=account2)
        balance(key2,self.initial+timedelta(seconds=10),account2,0.50)
        self.assertEqual(third.preflight(assignee=pool)["code"],"QUOTA_EXHAUSTED")
        self.assertFalse(third.release(rid)["released"])
        self.assertFalse(third.release(rid,unstarted_receipt="replacement")["released"])
        self.assertEqual(len(third.list_active_reservations()),1)
        self.assertNotIn(claim["receipt"],str(third.list_active_reservations()))
        self.assertTrue(third.release(rid,unstarted_receipt=claim["receipt"])["released"])
        self.assertTrue(third.preflight(assignee=pool)["allow"])

    def test_http_preflight_checks_same_durable_watermark_after_restart(self):
        import hashlib
        import json
        import time
        from starlette.testclient import TestClient
        from meowteam.unified import build_hub
        origin = "http://127.0.0.1:8770"
        state = self.root / "hub"
        older = datetime.now(timezone.utc) - timedelta(seconds=10)
        newer = older + timedelta(seconds=5)

        def request(row, otp):
            write_signed_observations(self.obs, {POOL:row}, SECRET)
            app = build_hub((), state_dir=state, require_default_leader=False, collector_secret=SECRET,
                            v1_quota_observations_path=self.obs, require_attested_quota=True,
                            v1_expected_pool_accounts={POOL:self.account})
            path = state / "bootstrap" / (hashlib.sha256(otp.encode()).hexdigest()+".json")
            path.write_text(json.dumps({"role":"leader", "expires_at":time.time()+30}))
            with TestClient(app, base_url=origin) as client:
                login = client.post("/api/hub/session/exchange",json={"code":otp},headers={"Origin":origin})
                self.assertEqual(login.status_code,200,login.text)
                verdict = client.get("/api/hub/budget/preflight?assignee=gemini-hydrogen")
                self.assertEqual(verdict.status_code,200,verdict.text)
                return verdict.json()

        negative = request(self.row(newer, weekly_pct=0),"fixture-quota-recovery-001")
        self.assertEqual(negative["code"],"QUOTA_EXHAUSTED")
        replay = request(self.row(older),"fixture-quota-recovery-002")
        self.assertEqual(replay["code"],"QUOTA_STALE")
        self.assertFalse(replay["allow"])

    def test_equal_stamp_conflicts_only_reduce_formal_admission_across_restart(self):
        gate = self.gate()
        start = self.row(five_hour_pct=20)
        write_signed_observations(self.obs,{POOL:start},SECRET)
        self.assertTrue(gate.preflight(assignee="gemini-neon")["allow"])
        for higher in (self.row(five_hour_pct=50), self.row(five_hour_pct=20,ttl_seconds=200)):
            write_signed_observations(self.obs,{POOL:higher},SECRET)
            self.assertEqual(gate.preflight(assignee="gemini-neon")["code"],"QUOTA_STALE")
        zero = self.row(weekly_pct=0)
        write_signed_observations(self.obs,{POOL:zero},SECRET)
        self.assertEqual(gate.preflight(assignee="gemini-neon")["code"],"QUOTA_EXHAUSTED")
        gate.close()
        restarted = self.gate()
        with self.assertRaises(ValueError):
            update_signed_pool_observations(self.obs,{POOL:start},SECRET)
        write_signed_observations(self.obs,{POOL:start},SECRET)
        self.assertEqual(restarted.preflight(assignee="gemini-hydrogen")["code"],"QUOTA_STALE")
        write_signed_observations(self.obs,{POOL:self.row(self.initial+timedelta(seconds=1))},SECRET)
        self.assertTrue(restarted.preflight(assignee="gemini-hydrogen")["allow"])

    def test_equal_stamp_legacy_explicit_exhaustion_cannot_become_positive(self):
        gate = BudgetGate(self.root/"legacy.sqlite",self.obs,collector_secret=SECRET,clock=lambda:self.now.timestamp())
        self.addCleanup(gate.close)
        at = self.initial.isoformat()
        zero = {"source":"collector:deepseek_wallet","checked_at":at,"balance_cny":0,"is_available":False}
        positive = {**zero,"balance_cny":100,"is_available":True}
        update_signed_pool_observations(self.obs,{"deepseek":zero},SECRET)
        self.assertEqual(gate.preflight(assignee="deepseek")["code"],"QUOTA_EXHAUSTED")
        with self.assertRaises(ValueError):
            update_signed_pool_observations(self.obs,{"deepseek":positive},SECRET)
        write_signed_observations(self.obs,{"deepseek":positive},SECRET)
        self.assertEqual(gate.preflight(assignee="deepseek")["code"],"QUOTA_STALE")

    def test_signature_domain_cannot_be_shadowed_by_row_contents(self):
        row = self.row()
        original = sign_observation(POOL,row,SECRET)
        with self.assertRaises(ValueError):
            sign_observation(POOL,{**row,"pool":"fixture-domain"},SECRET)
        self.assertFalse(self.verdict({**row,"pool":"fixture-domain","signature":original})["ok"])

    def test_corrupt_hmac_and_huge_numeric_ttl_fail_closed_without_throwing(self):
        gate = self.gate()
        row = self.row()
        import json
        self.obs.write_text(json.dumps({POOL:{**row,"signature":"错"*64}}))
        self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
        self.assertFalse(self.verdict({**row,"signature":"错"*64})["ok"])
        for changes in ({"weekly_pct": 10**1000}, {"ttl_seconds":10**1000}):
            row = self.row(**changes)
            write_signed_observations(self.obs,{POOL:row},SECRET)
            self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
            self.assertFalse(self.verdict({**row,"signature":sign_observation(POOL,row,SECRET)})["ok"])
