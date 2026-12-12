"""Offline contract tests; no actual host, OAuth session, provider or egress."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
import hashlib
import secrets
import tempfile
import threading
import unittest

from meowteam.budget import BudgetGate
from meowteam.deepseek_limits import AccountPermit, HostEvent, MODEL, PROVIDER, SOURCE, account_reference
from meowteam.quota_center import sign_observation
from meowteam.v1.deepseek_adapter import DeepSeekHarnessAdapter, DeepSeekWakeStore
from meowteam.v1.engine import EngineError, V1ControlEngine


def signed(value, key):
    domain = "deepseek/login/permit-v1" if isinstance(value, AccountPermit) else "deepseek/login/event-v1"
    return replace(value, signature=sign_observation(domain, asdict(value), key))


class OfflineHost:
    """Mutation and all egress share ONE lock. This fixture is not a Harness integration."""

    def __init__(self):
        self.lock = threading.Lock()
        self.key = secrets.token_bytes(32)
        self.uid_key = secrets.token_bytes(32)
        self.now = 1_800_000_000
        self.balance = 3_000_000
        self.provider = PROVIDER
        self.model = "deepseek-flash"
        self.allow_fallback = False
        self.login("account-a")
        self.sends = []
        self.starts = 0
        # Absolute synthetic max prices, including all effects. Not a provider price list.
        self.prices = {"model": 300_000, "retry": 300_000, "tool": 200_000}

    def login(self, uid):
        with self.lock:
            self.ref = account_reference(self.uid_key, uid) if uid else ""
            self.epoch = secrets.token_hex(32)

    def authorize(self, scope, *, reserve=800_000, ceiling=800_000):
        with self.lock:
            grant = AccountPermit(scope, SOURCE, self.ref, self.epoch, self.now, self.now + 60,
                                  self.balance, "CNY", "fixture-v1", ceiling, reserve, "")
            return signed(grant, self.key)

    def event(self, kind, amount=0, *, sequence=0, request_hash=""):
        event = HostEvent(self.grant.digest(), self.rid, kind, sequence, self.provider, self.ref, self.epoch,
                          self.now, self.balance, "CNY", "fixture-v1", amount, "", request_hash)
        return signed(event, self.key)

    def compare_and_start(self, grant, rid, adapter, args, *, cancelled=False):
        with self.lock:
            self.grant, self.rid = grant, rid
            self.adapter, self.args = adapter, args
            self.gate = adapter.budget_gate
            try:
                scope = adapter.account_scope(**args)
            except EngineError:
                self.gate.release(rid)
                return False
            if self.allow_fallback or self.model != scope.client_model:
                self.gate.release(rid)
                return False
            claim = self.gate.consume_launch(rid, execution_id=scope.dispatch_id, model=scope.model,
                                             launch_digest=grant.digest(), scope=scope, native=grant,
                                             start=self.event("start"))
            if not claim["allow"]:
                if claim["code"] != "CONFLICT":
                    self.gate.release(rid)
                return False
            self.claim = claim
            if cancelled:
                self.gate.release(rid, no_start=self.event("no_start"))
                return False
            self.starts += 1
            self.sequence = 0
            return True

    def uncertain(self):
        self.gate.freeze_native(self.rid)
        self.adapter.engine.hold_uncertain_dispatch(attempt_id=self.grant.scope.attempt_id,
                                                   dispatch_id=self.grant.scope.dispatch_id, source="fixture-host")

    def send(self, operation, *, timeout=False):
        with self.lock:
            try:
                scope = self.adapter.account_scope(**self.args)
            except EngineError:
                self.uncertain()
                return False
            if self.allow_fallback or self.model != scope.client_model or scope != self.grant.scope:
                self.uncertain()
                return False
            digest = hashlib.sha256(operation.encode()).hexdigest()
            event = self.event("charge", self.prices.get(operation), sequence=self.sequence + 1, request_hash=digest)
            if not self.gate.authorize_charge(self.rid, event, request_hash=digest)["allow"]:
                self.uncertain()
                return False
            self.sequence += 1
            self.sends.append(operation)
            if timeout:
                self.uncertain()
                raise TimeoutError("synthetic loss after handoff")
            return True


class NativeBudgetTests(unittest.TestCase):
    def setUp(self):
        self.host = OfflineHost()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.policy = dict(clock=lambda: self.host.now, expected_pool_accounts={"deepseek": self.host.ref})
        self.engine = V1ControlEngine(self.root / "engine.sqlite", enable_deepseek_dispatch=True,
                                      agy_brain_dir=self.root / "empty", **self.policy)
        self.addCleanup(self.engine.close)
        self.engine.set_pool_state(pool_id="deepseek", availability="AVAILABLE", max_slots=3, ttl_seconds=300)
        self.gate = self.new_gate()
        self.adapter = DeepSeekHarnessAdapter(engine=self.engine, state_store=DeepSeekWakeStore(self.root / "wake.db"),
                                             budget_gate=self.gate, dsh_bin="unavailable", sessions_dir=self.root)
        self.create("offline-first")

    def new_gate(self):
        gate = BudgetGate(self.root / "budget.sqlite", self.root / "no-key-wallet.json",
                          native_host_key=self.host.key, native_rate_id="fixture-v1", **self.policy)
        self.addCleanup(gate.close)
        return gate

    def create(self, dispatch, *, task=None):
        tid = task or self.engine.create_task(actor="owner", objective="native contract fixture")["task_id"]
        att = self.engine.dispatch_attempt(actor="owner", task_id=tid, dispatch_id=dispatch, model=MODEL,
                                           effort="low", workspace_path=str(self.workspace))["attempt"]
        self.args = {k: att[k] for k in ("task_id", "attempt_id", "dispatch_id", "workspace_path", "effort")}
        self.args.update(prompt="offline", model_id=MODEL)
        self.scope = self.adapter.account_scope(**self.args)

    def reserve(self, grant, *, scope=None, gate=None):
        scope = scope or self.scope
        return (gate or self.gate).reserve(assignee="deepseek", model=scope.model, execution_id=scope.dispatch_id,
                                          launch_digest=grant.digest(), scope=scope, native=grant)

    def prepare(self, **costs):
        self.grant = self.host.authorize(self.scope, **costs)
        claim = self.reserve(self.grant)
        self.assertTrue(claim["allow"], claim["code"])
        self.rid = claim["reservation_id"]

    def start(self):
        return self.host.compare_and_start(self.grant, self.rid, self.adapter, self.args)

    def running(self, **costs):
        self.prepare(**costs)
        self.assertTrue(self.start())

    def assert_frozen(self):
        self.assertEqual(len(self.gate.list_active_reservations()), 1)
        self.assertEqual(self.engine.get_attempt(self.scope.attempt_id)["status"], "RECONCILING")
        self.assertFalse(self.reserve(self.grant)["allow"])

    def test_equal_balance_account_switch_before_atomic_start(self):
        self.prepare()
        self.host.login("account-b")
        self.assertEqual(self.host.balance, self.grant.balance_micro)
        self.assertFalse(self.start())
        self.assertFalse(self.gate.list_active_reservations() or self.host.starts or self.host.sends)

    def test_signed_out_before_start(self):
        self.prepare()
        self.host.login(None)
        self.assertFalse(self.start())
        self.assertFalse(self.host.starts or self.host.sends)

    def test_same_uid_new_epoch_needs_new_authorization(self):
        self.prepare()
        first = self.grant
        self.host.login("account-a")
        self.assertEqual(first.account_ref, self.host.ref)
        self.assertNotEqual(first.login_epoch, self.host.epoch)
        self.assertFalse(self.start())
        self.assertFalse(self.reserve(first)["allow"])
        self.engine.fail_attempt(attempt_id=self.scope.attempt_id, dispatch_id=self.scope.dispatch_id, reason="no start")
        self.create("offline-relogin", task=self.scope.task_id)
        self.assertFalse(self.reserve(first)["allow"])
        self.running()
        self.assertEqual(self.host.starts, 1)
        self.assertFalse(self.host.sends)

    def test_mid_run_account_switch_freezes_and_never_retries(self):
        self.running()
        self.assertTrue(self.host.send("model"))
        self.host.login("account-b")
        self.assertFalse(self.host.send("tool"))
        self.host.login("account-a")
        self.assertFalse(self.host.send("retry"))
        self.assertEqual(self.host.sends, ["model"])
        self.assert_frozen()

    def test_cross_task_attempt_dispatch_and_prompt_replay(self):
        grant = self.host.authorize(self.scope)
        for field in ("task_id", "attempt_id", "dispatch_id", "binding"):
            self.assertFalse(self.reserve(grant, scope=replace(self.scope, **{field: "foreign"}))["allow"])
        self.create("offline-another")
        self.assertFalse(self.reserve(grant)["allow"])
        self.prepare()
        self.args["prompt"] = "changed"
        self.assertFalse(self.start())
        self.assertFalse(self.host.sends or self.host.starts)

    def test_no_cross_authorization_by_key_wallet_or_auto_fallback(self):
        g = self.host.authorize(self.scope)
        for route in ("deepseek-official", "deepseek-api-key", "auto"):
            scope = replace(self.scope, provider=route)
            self.assertFalse(self.reserve(self.host.authorize(scope), scope=scope)["allow"])
        self.assertFalse(self.reserve(signed(replace(g, source="collector:deepseek_wallet"), self.host.key))["allow"])
        self.assertFalse(self.gate.reserve(assignee="deepseek", model=MODEL, execution_id="key-only")["allow"])
        self.prepare()
        self.host.provider = "deepseek-api-key"
        self.assertFalse(self.start())
        self.assertFalse(self.host.starts or self.host.sends)

    def test_installed_profile_allows_fallback(self):
        self.prepare()
        self.host.allow_fallback = True
        self.assertFalse(self.start())
        self.assertFalse(self.host.starts or self.host.sends)
        self.assertIn("EXECUTION_ADMISSION_REQUIRED", self.adapter.wake_blockers())

    def test_authority_freshness_and_rate_validation(self):
        g = self.host.authorize(self.scope)
        for changes in (dict(observed_at=g.observed_at + 1), dict(expires_at=g.expires_at + 1),
                        dict(expires_at=g.observed_at), dict(account_ref="f"*64), dict(login_epoch=""),
                        dict(currency="USD"), dict(rate_id="outdated"), dict(balance_micro=1),
                        dict(reserve_micro=0), dict(reserve_micro=True), dict(task_ceiling_micro=1),
                        dict(balance_micro=1.01), dict(observed_at=float("nan"))):
            with self.subTest(fields=list(changes)):
                self.assertFalse(self.reserve(signed(replace(g, **changes), self.host.key))["allow"])
        self.assertFalse(self.reserve(replace(g, balance_micro=g.balance_micro + 1))["allow"])
        self.assertFalse(self.reserve(signed(g, secrets.token_bytes(32)))["allow"])
        self.assertFalse(self.gate.list_active_reservations() or self.host.sends)

    def test_launch_and_egress_expiry(self):
        self.prepare()
        self.host.now += 60
        self.assertFalse(self.start())
        self.assertFalse(self.gate.list_active_reservations() or self.host.sends)
        self.create("offline-expired")
        self.running()
        self.host.now += 60
        self.assertFalse(self.host.send("model"))
        self.assert_frozen()

    def test_timeout_after_send_keeps_reserve_even_on_restart(self):
        self.running()
        with self.assertRaises(TimeoutError):
            self.host.send("model", timeout=True)
        self.assert_frozen()
        restarted = self.new_gate()
        self.assertFalse(self.reserve(self.grant, gate=restarted)["allow"])
        self.assertFalse(restarted.release(self.rid, unstarted_receipt=self.host.claim["receipt"])["released"])
        self.assertFalse(restarted.commit(self.rid, actual_cost=0)["committed"])
        self.assertFalse(self.host.send("retry"))
        self.assertEqual(self.host.sends, ["model"])

    def test_unknown_charge_disallows_supplier(self):
        self.running()
        self.assertFalse(self.host.send("unknown"))
        self.assertFalse(self.host.sends)
        self.assert_frozen()

    def test_conservative_sum_includes_tools_and_retries(self):
        self.running()
        for operation in ("model", "tool", "retry"):
            self.assertTrue(self.host.send(operation))
        self.assertFalse(self.host.send("tool"))
        self.assertEqual(self.host.sends, ["model", "tool", "retry"])
        self.assert_frozen()

    def test_concurrent_charges_cannot_overrun_and_duplicate_start_denied(self):
        self.running(reserve=300_000)
        self.assertFalse(self.start())
        with ThreadPoolExecutor(4) as workers:
            results = list(workers.map(self.host.send, ["model"] * 4))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.host.sends, ["model"])
        self.assert_frozen()

    def test_duplicate_signed_charge_one_winner_even_without_host_mutex(self):
        self.running()
        digest = "a" * 64
        quote = self.host.event("charge", 300_000, sequence=1, request_hash=digest)
        with ThreadPoolExecutor(4) as workers:
            results = list(workers.map(lambda _: self.gate.authorize_charge(self.rid, quote, request_hash=digest),
                                       range(4)))
        self.assertEqual(sum(x["allow"] for x in results), 1)
        self.assertFalse(self.gate.release(self.rid, unstarted_receipt=self.host.claim["receipt"])["released"])

    def test_wrong_request_digest_or_wrong_signed_channel_blocked(self):
        self.running()
        quote = self.host.event("charge", 300_000, sequence=1, request_hash="a"*64)
        self.assertFalse(self.gate.authorize_charge(self.rid, quote, request_hash="b"*64)["allow"])
        self.assertFalse(self.host.sends)

    def test_receipts_only_never_delta_and_task_cap_across_attempts(self):
        self.running()
        self.assertTrue(self.host.send("model"))
        self.host.balance -= 100_000
        self.assertFalse(self.gate.commit(self.rid, 0.1)["committed"])
        wrong = self.host.event("settled", 100_000, sequence=1)
        self.assertFalse(self.gate.commit(self.rid, settlement=replace(wrong, amount_micro=1))["committed"])
        self.assertFalse(self.gate.commit(self.rid, settlement=self.host.event("settled", 400_000, sequence=1))["committed"])
        self.assertTrue(self.gate.commit(self.rid, settlement=wrong)["committed"])
        self.assertFalse(self.gate.list_active_reservations())
        self.engine.fail_attempt(attempt_id=self.scope.attempt_id, dispatch_id=self.scope.dispatch_id, reason="rework")
        self.create("offline-rework", task=self.scope.task_id)
        too_much = self.host.authorize(self.scope)
        self.assertEqual(self.reserve(too_much)["code"], "BUDGET_TASK")
        self.assertFalse(self.reserve(self.host.authorize(self.scope, ceiling=900_000))["allow"])
        self.running(reserve=700_000)
        self.assertFalse(self.gate.commit(self.rid, settlement=wrong)["committed"])
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    def test_cancel_before_launch_releases_but_after_charge_needs_reconciliation(self):
        self.prepare()
        self.engine.request_cancel(actor="owner", task_id=self.scope.task_id, attempt_id=self.scope.attempt_id,
                                   dispatch_id=self.scope.dispatch_id, reason="offline cancel")
        self.assertFalse(self.start())
        self.assertFalse(self.gate.list_active_reservations())
        self.create("offline-cancel")
        self.running()
        self.assertTrue(self.host.send("tool"))
        self.engine.request_cancel(actor="owner", task_id=self.scope.task_id, attempt_id=self.scope.attempt_id,
                                   dispatch_id=self.scope.dispatch_id, reason="offline cancel")
        self.assertFalse(self.host.send("retry"))
        self.assertFalse(self.gate.release(self.rid, no_start=self.host.event("no_start", sequence=1))["released"])
        self.assert_frozen()

    def test_signed_known_no_start_release(self):
        self.prepare()
        self.assertFalse(self.host.compare_and_start(self.grant, self.rid, self.adapter, self.args, cancelled=True))
        self.assertFalse(self.gate.list_active_reservations() or self.host.sends or self.host.starts)

    def test_drift_below_reserved_balance_or_route_keeps_funds_held(self):
        self.running()
        self.host.balance = 799_999
        self.assertFalse(self.host.send("model"))
        self.assertFalse(self.host.sends)
        self.assert_frozen()

    def test_model_profile_changes_after_launch(self):
        self.running()
        self.host.model = "other-model"
        self.assertFalse(self.host.send("model"))
        self.assertFalse(self.host.sends)
        self.assert_frozen()

    def test_restart_never_auto_continues_an_unclaimed_prior_authorization(self):
        self.prepare()
        restarted = self.new_gate()
        start = signed(HostEvent(self.grant.digest(), self.rid, "start", 0, PROVIDER, self.host.ref,
                                 self.host.epoch, self.host.now, self.host.balance, "CNY", "fixture-v1", 0, ""),
                       self.host.key)
        result = restarted.consume_launch(self.rid, execution_id=self.scope.dispatch_id, model=MODEL,
                                          launch_digest=self.grant.digest(), native=self.grant,
                                          scope=self.scope, start=start)
        self.assertFalse(result["allow"])
        self.assertFalse(self.host.starts or self.host.sends)

    def test_delayed_authoritative_receipt_requires_original_authority(self):
        self.running()
        self.assertTrue(self.host.send("model"))
        self.host.uncertain()
        self.host.now += 120
        receipt = self.host.event("settled", 100_000, sequence=1)
        restarted = self.new_gate()
        self.host.key = secrets.token_bytes(32)
        other = self.new_gate()
        self.assertFalse(other.commit(self.rid, settlement=signed(receipt, self.host.key))["committed"])
        self.assertTrue(restarted.commit(self.rid, settlement=receipt)["committed"])
        self.assertFalse(restarted.list_active_reservations())

    def test_restart_does_not_drop_native_requirement_or_restore_key_fallback(self):
        self.prepare()
        self.assertTrue(self.gate.release(self.rid)["released"])
        legacy = BudgetGate(self.root / "budget.sqlite", self.root / "no-wallet.json")
        self.addCleanup(legacy.close)
        result = legacy.reserve(assignee="deepseek", model=MODEL, execution_id="after-restart")
        self.assertEqual(result["code"], "QUOTA_UNVERIFIED")

    def test_shared_wallet_and_daily_cap_are_still_enforced(self):
        self.host.balance = 1_000_000
        self.prepare()
        self.create("offline-other")
        self.assertEqual(self.reserve(self.host.authorize(self.scope))["code"], "QUOTA_EXHAUSTED")
        self.host.balance = 10_000_000
        self.gate.config["daily_cap"]["deepseek"] = 1.0
        self.assertEqual(self.reserve(self.host.authorize(self.scope))["code"], "BUDGET_GLOBAL")
        self.assertEqual(len(self.gate.list_active_reservations()), 1)
