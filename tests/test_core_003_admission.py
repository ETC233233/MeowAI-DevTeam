"""Offline regression for the formal entry points and shared budget ledger."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from meowteam.budget import BudgetGate
from meowteam.unified import DispatchDedupStore, IDEMPOTENCY_TTL
from meowteam.v1.cockpit import LiveAntigravityDriver
from meowteam.v1.engine import EngineError
from test_unified_gate import TEST_COLLECTOR_SECRET, write_snapshot


class BudgetAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.now = 1797033590

    def gate(self):
        gate = BudgetGate(self.root / "budget.sqlite3", self.root / "observed.json",
                          clock=lambda: self.now, collector_secret=TEST_COLLECTOR_SECRET)
        self.addCleanup(gate.close)
        return gate

    def observation(self, balance, *, ttl=120):
        write_snapshot(self.root / "observed.json", deepseek={
            "source": "collector:deepseek_wallet",
            "balance_cny": balance,
            "today_cny": 0,
            "checked_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
            "ttl_seconds": ttl,
        })

    def reserve(self, gate, key, *, model="deepseek-flash"):
        return gate.reserve(assignee="deepseek", model=model, execution_id=key, estimated_cost=0.06)

    def claim_fixture(self, gate, key="claim"):
        args = dict(execution_id=key, model="deepseek-flash", launch_digest="a"*64)
        result = gate.reserve(assignee="deepseek", estimated_cost=0.06, **args)
        self.assertTrue(result["allow"])
        return result["reservation_id"], args

    def test_deepseek_has_no_per_task_limit_but_daily_and_wallet_limits_hold(self):
        gate = self.gate()
        self.observation(50)
        args = dict(assignee="deepseek", execution_id="above-old-limit", estimated_cost=7)
        self.assertTrue(gate.preflight(**args)["allow"])
        self.assertTrue(gate.reserve(**args)["allow"])
        self.assertEqual(gate.reserve(**dict(args, execution_id="over-day"))["code"], "BUDGET_GLOBAL")
        pools = gate.budget_view()["pools"]
        self.assertIsNone(pools["deepseek"]["task_cap"])
        self.assertEqual(pools["gemini"]["task_cap"], 5)
        gate.config["member_daily_cap"] = 7
        self.assertEqual(self.reserve(gate, "member")["code"], "BUDGET_MEMBER")
        self.observation(7)
        self.assertEqual(self.reserve(gate, "wallet")["code"], "QUOTA_EXHAUSTED")

    def test_actual_cost_above_estimate_stops_pending_launch(self):
        gate = self.gate()
        self.observation(50)
        first = self.reserve(gate, "first")
        rid, args = self.claim_fixture(gate)
        self.assertTrue(gate.commit(first["reservation_id"], actual_cost=11)["committed"])
        self.assertEqual(gate.consume_launch(rid, **args)["code"], "BUDGET_GLOBAL")
        self.assertEqual(gate.budget_view()["pools"]["deepseek"]["actual_committed"], 11)

    def test_claim_is_single_use_across_process_connections_and_restart(self):
        self.observation(1)
        one, two = self.gate(), self.gate()
        rid, args = self.claim_fixture(one)
        for key in args:
            wrong = dict(args)
            wrong[key] = "b"*64
            self.assertFalse(one.consume_launch(rid, **wrong)["allow"])
        barrier = threading.Barrier(2, timeout=5)
        def consume(gate):
            barrier.wait()
            return gate.consume_launch(rid, **args)["allow"]
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sum(workers.map(consume, (one, two))), 1)
        self.assertFalse(self.gate().consume_launch(rid, **args)["allow"])

    def test_only_claimant_can_confirm_failed_start_and_unclaimed_cannot_settle(self):
        gate = self.gate()
        self.observation(1)
        rid, args = self.claim_fixture(gate)
        self.assertFalse(gate.commit(rid)["committed"])
        claim = gate.consume_launch(rid, **args)
        self.assertTrue(claim["allow"])
        restarted = self.gate()
        self.assertFalse(restarted.release(rid)["released"])
        self.assertFalse(restarted.release(rid, unstarted_receipt="incorrect")["released"])
        self.assertNotIn(claim["receipt"], str(restarted.list_active_reservations()))
        self.assertTrue(gate.release(rid, unstarted_receipt=claim["receipt"])["released"])

    def test_change_of_account_policy_cannot_consume_existing_claim(self):
        gate = self.gate()
        self.observation(1)
        rid, args = self.claim_fixture(gate)
        other = BudgetGate(self.root / "budget.sqlite3", self.root / "observed.json",
                           clock=lambda: self.now, collector_secret=TEST_COLLECTOR_SECRET,
                           expected_pool_accounts={"deepseek": "different-account"})
        self.addCleanup(other.close)
        self.assertEqual(other.consume_launch(rid, **args)["code"], "CONFLICT")
        self.assertTrue(gate.consume_launch(rid, **args)["allow"])

    def test_claim_never_extends_original_ttl_or_ignores_reduced_balance(self):
        gate = self.gate()
        self.observation(1, ttl=3)
        rid, args = self.claim_fixture(gate)
        self.now += 3
        self.observation(1)
        self.assertEqual(gate.consume_launch(rid, **args)["code"], "QUOTA_EXPIRED")
        rid, args = self.claim_fixture(gate, "second")
        self.observation(0.04)
        self.assertEqual(gate.consume_launch(rid, **args)["code"], "QUOTA_EXHAUSTED")
        self.assertEqual(len(gate.list_active_reservations()), 2)

    def test_pending_claim_rechecks_explicit_wallet_unavailability(self):
        gate = self.gate()
        self.observation(10)
        rid, args = self.claim_fixture(gate)
        self.now += 1
        write_snapshot(self.root / "observed.json", deepseek={
            "source": "collector:deepseek_wallet", "balance_cny": 10, "is_available": False,
            "checked_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
        })
        self.assertEqual(gate.consume_launch(rid, **args), {"allow": False, "code": "QUOTA_EXHAUSTED"})
        self.assertEqual(len(gate.list_active_reservations()), 1)

    def test_released_generation_cannot_settle_or_cancel_retry(self):
        gate = self.gate()
        self.observation(1)
        old, args = self.claim_fixture(gate)
        self.assertTrue(gate.release(old)["released"])
        new, args = self.claim_fixture(gate)
        self.assertNotEqual(old, new)
        self.assertFalse(gate.consume_launch(old, **args)["allow"])
        self.assertFalse(gate.commit(old)["committed"])
        self.assertFalse(gate.release(old)["released"])
        self.assertTrue(gate.consume_launch(new, **args)["allow"])

    def test_unknown_stale_insufficient_and_new_valid_observation(self):
        gate = self.gate()
        self.assertEqual(self.reserve(gate, "unknown")["code"], "QUOTA_UNKNOWN")
        self.observation(0.03)
        self.assertEqual(self.reserve(gate, "insufficient")["code"], "QUOTA_EXHAUSTED")
        self.observation(0.15)
        self.now += 121
        self.assertEqual(self.reserve(gate, "stale")["code"], "QUOTA_STALE")
        self.observation(0.15)
        self.assertTrue(self.reserve(gate, "funded")["allow"])

    def test_two_connections_and_restart_hold_cross_midnight(self):
        one, two = self.gate(), self.gate()
        self.observation(0.10)
        barrier = threading.Barrier(2, timeout=5)

        def race(gate, key):
            barrier.wait()
            return self.reserve(gate, key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(race, g, k) for g, k in ((one, "request-a"), (two, "request-b"))]
            results = [f.result() for f in futures]
        self.assertEqual(sum(r["allow"] for r in results), 1)
        self.now += 86400
        self.observation(0.10)
        restarted = self.gate()
        self.assertEqual(self.reserve(restarted, "new-day")["code"], "QUOTA_EXHAUSTED")
        self.assertAlmostEqual(restarted.budget_view()["pools"]["deepseek"]["reserved"], 0.06)

    def test_settlement_does_not_reuse_pre_spend_wallet_balance(self):
        self.observation(0.10)
        gate = self.gate()
        reservation = self.reserve(gate, "run")
        self.now += 1
        self.assertTrue(gate.commit(reservation["reservation_id"], actual_cost=0.06)["committed"])
        self.assertEqual(self.reserve(gate, "new")["code"], "QUOTA_EXHAUSTED")
        self.now += 1
        self.observation(0.10)
        self.assertTrue(self.reserve(gate, "new")["allow"])

    def test_settlement_labels_and_replay_are_stable(self):
        self.observation(0.20)
        gate = self.gate()
        first = self.reserve(gate, "first")
        again = self.reserve(gate, "first")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["reservation_id"], first["reservation_id"])
        self.assertEqual(self.reserve(gate, "first", model="other")["code"], "CONFLICT")
        self.assertIsNone(gate.commit(first["reservation_id"])["actual_cost"])
        self.assertIsNone(gate.commit(first["reservation_id"], actual_cost=0.02)["actual_cost"])
        second = self.reserve(gate, "second")
        self.assertEqual(gate.commit(second["reservation_id"], actual_cost=0.02)["actual_cost"], 0.02)
        view = gate.budget_view()["pools"]["deepseek"]
        self.assertAlmostEqual(view["actual_committed"], 0.02)
        self.assertAlmostEqual(view["estimated_or_legacy_committed"], 0.06)

    def test_crash_and_expiry_do_not_unlock_an_unknown_dispatch(self):
        path = self.root / "dispatch.sqlite3"
        with patch("meowteam.unified.time.time", return_value=self.now):
            store = DispatchDedupStore(path)
            self.assertEqual(store.acquire("same-key", "original")[0], "acquired")
        with patch("meowteam.unified.time.time", return_value=self.now + IDEMPOTENCY_TTL + 1):
            restarted = DispatchDedupStore(path)
            self.assertEqual(restarted.acquire("same-key", "original")[0], "ambiguous")
            self.assertEqual(restarted.acquire("fresh-key", "original")[0], "ambiguous")

    def test_real_cockpit_driver_has_no_ungated_send_or_new_session(self):
        driver = LiveAntigravityDriver(binary="unreachable-fixture")
        with patch.object(driver._base, "_run") as spy:
            for action in (lambda: driver.send_message("fixture-session", "fixture"),
                           lambda: driver.new_conversation("fixture")):
                with self.assertRaises(EngineError) as rejected:
                    action()
                self.assertEqual(rejected.exception.code, "EXECUTION_ADMISSION_REQUIRED")
            spy.assert_not_called()
