"""Fixture tests for DeepSeek Harness thin adapter, wake probe, cash-pool gate, and handoff."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from meowteam.budget import BudgetGate
from meowteam.quota_center import write_signed_observations
from meowteam.v1.cockpit import zstd_decompression_available
from meowteam.v1.deepseek_adapter import (
    DeepSeekHarnessAdapter,
    DeepSeekWakeStore,
    RunnerNotStarted,
    build_dsh_model_patch_yaml,
    build_handoff_recovery_prompt,
    extract_deepseek_param_evidence,
)
from meowteam.v1.engine import EngineError, V1ControlEngine

TEST_COLLECTOR_SECRET = b"dsh-adapter-fixture-secret-0123456789"


def _compress_zstd_events(*events: dict) -> bytes:
    payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8")
    try:
        import compression.zstd as _czstd

        return _czstd.compress(payload)
    except ImportError:
        import zstandard as _zstandard

        return _zstandard.ZstdCompressor().compress(payload)


class DeepSeekAdapterFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()  # Match the launch gate's canonical path contract.
        self.engine = V1ControlEngine(self.root / "v1.sqlite3")
        self.addCleanup(self.engine.close)
        self.store = DeepSeekWakeStore(self.root / "dsh_wake.sqlite3")
        self.sessions_dir = self.root / "dsh-sessions"
        (self.sessions_dir / "ws-test").mkdir(parents=True)

    def _enable_deepseek_pool_in_fixture(self, *, max_slots: int = 1) -> None:
        self.engine.set_pool_state(
            pool_id="deepseek",
            availability="AVAILABLE",
            max_slots=max_slots,
            source="fixture_balance_ok",
            ttl_seconds=300,
        )

    def _make_funded_budget_gate(self, *, balance_cny: float = 5.0, name: str = "budget_funded") -> BudgetGate:
        obs_path = self.root / f"{name}_obs.json"
        write_signed_observations(
            obs_path,
            {
                "deepseek": {
                    "source": "collector:deepseek_wallet",
                    "balance_cny": balance_cny,
                    "today_cny": 0.0,
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                }
            },
            TEST_COLLECTOR_SECRET,
        )
        gate = BudgetGate(self.root / f"{name}.sqlite3", obs_path, collector_secret=TEST_COLLECTOR_SECRET)
        self.addCleanup(gate.close)
        return gate

    def _create_open_attempt(self, *, entrypoint: str = "deepseek_harness_headless", effort: str = "low", dispatch_id: str = "dsh-disp-01") -> tuple[dict, dict]:
        task = self.engine.create_task(
            actor="owner",
            objective="DSH fixture low-risk offline task",
            repo_ref="sample-repo",
            base_sha="base1111",
            acceptance_criteria=["离线测试通过"],
        )
        # Insert a valid deepseek attempt row directly via engine transaction (fixture only, keeping Stage-1 profiles frozen)
        now_iso = self.engine._now_iso()
        att_id = f"att-{dispatch_id}"
        with self.engine._tx() as conn:
            conn.execute(
                """
                INSERT INTO attempts(
                    attempt_id, task_id, session_id, dispatch_id, request_hash,
                    pool_id, model_id, effort, status, cancel_requested,
                    workspace_path, lease_expires_at, infra_heartbeat_at,
                    client_entrypoint, created_at, updated_at
                ) VALUES (?, ?, NULL, ?, ?, 'deepseek', 'deepseek-v4.1-flash-1017', ?, 'DISPATCHING', 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    att_id,
                    task["task_id"],
                    dispatch_id,
                    f"hash-{dispatch_id}",
                    effort,
                    str(self.root),
                    self.engine._now() + 300,
                    self.engine._now(),
                    entrypoint,
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE tasks SET active_attempt_id=?, updated_at=? WHERE task_id=?",
                (att_id, now_iso, task["task_id"]),
            )
        return task, self.engine.get_attempt(att_id)

    @staticmethod
    def _receipt(session_id="session-fixture", **changes):
        return {**dict(evidence_found=True, session_id=session_id, observed_provider="deepseek-account",
                       observed_model="deepseek-flash", observed_effort="low", observed_cost_cny=0.05,
                       evidence_ref="fixture"), **changes}

    def _settlement_fixture(self):
        self._enable_deepseek_pool_in_fixture()
        task, att = self._create_open_attempt()
        budget = self._make_funded_budget_gate()
        calls = []
        def runner(cmd, **kwargs):
            calls.append(1)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"sessionId":"session-fixture"}', stderr="")
        adapter = DeepSeekHarnessAdapter(engine=self.engine, state_store=self.store, budget_gate=budget,
                                         dsh_bin="dsh.cmd", sessions_dir=self.sessions_dir, runner=runner)
        args = dict(task_id=task["task_id"], attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                    prompt="fixture", workspace_path=str(self.root))
        return adapter, budget, args, calls

    def test_callable_is_not_identity_proof(self):
        adapter, budget, args, calls = self._settlement_fixture()
        self.engine.require_attested_quota = True
        with patch.object(adapter, "_check_v1_pool_only", return_value={"allowed": True}):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["gate"]["code"], "ACCOUNT_UNVERIFIED")
        self.assertFalse(calls)
        self.assertFalse(budget.list_active_reservations())

    def test_model_patch_failure_releases_before_launch(self):
        adapter, budget, args, calls = self._settlement_fixture()
        with patch("meowteam.v1.deepseek_adapter.tempfile.mkstemp", side_effect=OSError("full")):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["outcome"], "FAILED_NOT_STARTED")
        self.assertFalse(calls)
        self.assertFalse(budget.list_active_reservations())

    def test_disconnect_after_send_keeps_budget_and_redacts_command(self):
        adapter, budget, args, calls = self._settlement_fixture()
        def disconnect(*a, **kw):
            calls.append(1)
            raise BrokenPipeError("private-command-marker")
        adapter._runner = disconnect
        result = adapter.trigger_attempt(**args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertNotIn("private-command-marker", str(result))
        self.assertEqual(adapter.trigger_attempt(**args)["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertEqual(calls, [1])
        self.assertEqual(len(budget.list_active_reservations()), 1)

    def test_pending_webhook_is_never_overwritten(self):
        self._enable_deepseek_pool_in_fixture()
        entry = "deepseek_harness_webhook"
        task, att = self._create_open_attempt(dispatch_id="pending-wh", entrypoint=entry)
        budget = self._make_funded_budget_gate()
        adapter = DeepSeekHarnessAdapter(engine=self.engine, state_store=self.store,
            budget_gate=budget, dsh_bin="dsh.cmd", sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: self.fail("unexpected launch"))
        target = self.root / "pending.trigger"
        target.write_bytes(b"prior dispatch")
        with self.assertRaises(EngineError) as error:
            adapter.trigger_attempt(task_id=task["task_id"], attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"], prompt="new", workspace_path=str(self.root),
                entrypoint=entry, effort=None, webhook_trigger_file=target)
        self.assertEqual(error.exception.code, "WEBHOOK_TRIGGER_FAILED")
        self.assertEqual(target.read_bytes(), b"prior dispatch")
        self.assertFalse(list(self.root.glob("*.tmp")))
        self.assertFalse(budget.list_active_reservations())

    def test_same_model_on_api_key_route_does_not_settle_account_wallet(self):
        adapter, budget, args, calls = self._settlement_fixture()
        evidence = dict(evidence_found=True, observed_model="deepseek-flash", observed_effort="low",
                        observed_provider="deepseek-official", observed_cost_cny=0.1, evidence_ref="fixture")
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=evidence):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertEqual(result["param_verification"]["status"], "MISMATCH")
        self.assertFalse(result["param_verification"]["provider_matched"])
        self.assertTrue(result["param_verification"]["model_matched"])
        self.assertEqual(len(budget.list_active_reservations()), 1)
        self.assertEqual(adapter.trigger_attempt(**args)["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertEqual(len(calls), 1)

    def test_wallet_drop_after_reserve_denies_before_runner(self):
        adapter, budget, args, calls = self._settlement_fixture()
        reserve = budget.reserve
        def drain(**kwargs):
            result = reserve(**kwargs)
            self.assertTrue(result["allow"])
            write_signed_observations(budget.observations_path, {"deepseek": {
                "source": "collector:deepseek_wallet", "balance_cny": 0.0, "today_cny": 0.0,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }}, TEST_COLLECTOR_SECRET)
            return result
        with patch.object(budget, "reserve", side_effect=drain):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["gate"]["code"], "QUOTA_EXHAUSTED")
        self.assertFalse(budget.list_active_reservations())
        self.assertFalse(calls)

    def test_racing_claimant_never_releases_or_exposes_receipt(self):
        adapter, budget, args, calls = self._settlement_fixture()
        consume = budget.consume_launch
        receipts = []
        def race(*a, **kw):
            receipts.append(consume(*a, **kw)["receipt"])
            return consume(*a, **kw)
        with patch.object(budget, "consume_launch", side_effect=race):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertNotIn(receipts[0], str(result))
        self.assertEqual(len(budget.list_active_reservations()), 1)
        self.assertFalse(calls)

    def test_cancel_after_reservation_releases_only_unstarted_work(self):
        adapter, budget, args, calls = self._settlement_fixture()
        reserve = budget.reserve
        def cancel(**kwargs):
            result = reserve(**kwargs)
            self.assertTrue(result["allow"])
            with self.engine._tx() as conn:
                conn.execute("UPDATE attempts SET cancel_requested=1 WHERE attempt_id=?", (args["attempt_id"],))
            return result
        with patch.object(budget, "reserve", side_effect=cancel):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
        self.assertFalse(calls)
        self.assertFalse(budget.list_active_reservations())

    def test_no_entrypoint_or_effort_switch_and_expired_lease(self):
        adapter, budget, args, calls = self._settlement_fixture()
        for change in (dict(effort="high"), dict(entrypoint="deepseek_harness_webhook", effort=None)):
            result = adapter.trigger_attempt(**args, **change)
            self.assertEqual(result["gate"]["code"], "ATTEMPT_PARAMETER_MISMATCH")
        with self.engine._tx() as conn:
            conn.execute("UPDATE attempts SET lease_expires_at=0 WHERE attempt_id=?", (args["attempt_id"],))
        self.assertEqual(adapter.trigger_attempt(**args)["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
        self.assertFalse(calls)
        self.assertFalse(budget.list_active_reservations())

    def test_crash_before_settlement_keeps_reservation_for_restart(self):
        adapter, budget, args, calls = self._settlement_fixture()
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=self._receipt()), \
                patch.object(budget, "commit", side_effect=RuntimeError("simulated crash")):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                adapter.trigger_attempt(**args)
        self.assertEqual(self.store.list_incomplete()[0]["state"], "settling")
        adapter.store = DeepSeekWakeStore(self.root / "dsh_wake.sqlite3")
        result = adapter.reconcile_after_restart()
        self.assertEqual(result[0]["action"], "held_reconciling")
        self.assertFalse(result[0]["relaunched"])
        self.assertEqual(len(budget.list_active_reservations()), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(adapter.reconcile_after_restart(), [])

    def test_failed_settlement_cannot_report_completion(self):
        adapter, budget, args, calls = self._settlement_fixture()
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=self._receipt()), \
                patch.object(budget, "commit", return_value={"committed": False, "code": "CONFLICT"}):
            result = adapter.trigger_attempt(**args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertEqual(result["launch"]["state"], "uncertain")
        self.assertEqual(len(budget.list_active_reservations()), 1)

    def test_cash_pool_gate_blocks_when_balance_unknown_never_bypasses(self) -> None:
        gate = BudgetGate(self.root / "budget.sqlite3", self.root / "quota-observations.json")
        self.addCleanup(gate.close)
        called = []

        def fake_runner(*args, **kwargs):
            called.append(args)
            return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )
        task, att = self._create_open_attempt(dispatch_id="dsh-gate-block-01")
        res = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="run offline check",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(res["outcome"], "GATE_BLOCKED")
        self.assertFalse(res["dispatched"])
        self.assertEqual(res["gate"]["code"], "QUOTA_UNKNOWN")
        self.assertEqual(len(called), 0)

        # Also blocked when BudgetGate itself is missing (BOTH headless & webhook!)
        self._enable_deepseek_pool_in_fixture()
        adapter_no_gate = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=None,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )
        r_missing_headless = adapter_no_gate.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="missing gate headless",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(r_missing_headless["outcome"], "GATE_BLOCKED")
        self.assertEqual(r_missing_headless["gate"]["code"], "BUDGET_GATE_REQUIRED")
        self.assertFalse(r_missing_headless["dispatched"])

        wh_file = self.root / "wh-blocked.trigger"
        r_missing_wh = adapter_no_gate.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="missing gate webhook",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_webhook",
            model_id="deepseek-v4.1-flash-1017",
            effort=None,
            webhook_trigger_file=wh_file,
        )
        self.assertEqual(r_missing_wh["outcome"], "GATE_BLOCKED")
        self.assertEqual(r_missing_wh["gate"]["code"], "BUDGET_GATE_REQUIRED")
        self.assertFalse(wh_file.exists())
        self.assertEqual(len(called), 0)

    def test_concurrent_reservation_duplicate_dispatch_and_uncertain_never_releases_budget(self) -> None:
        # 1. Concurrent atomic reservations: balance 0.06 CNY only covers ONE 0.05 CNY run even with 2 V1 slots!
        self._enable_deepseek_pool_in_fixture(max_slots=2)
        tight_gate = self._make_funded_budget_gate(balance_cny=0.06, name="budget_tight")
        t1, a1 = self._create_open_attempt(dispatch_id="dsh-conc-01")
        t2, a2 = self._create_open_attempt(dispatch_id="dsh-conc-02")

        barrier = threading.Barrier(2)
        other_done = threading.Event()
        started: list[str] = []
        started_lock = threading.Lock()

        def slow_runner(cmd, **kwargs):
            with started_lock:
                started.append(cmd[-1])
            # Hold reservation active while the concurrent thread attempts BudgetGate.reserve()
            other_done.wait(timeout=2.0)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"sessionId": "session-conc-1"}) + "\n", stderr="")

        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=tight_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=slow_runner,
        )
        results: list[dict] = []

        def worker(task_d, att_d, label):
            barrier.wait()
            try:
                r = adapter.trigger_attempt(
                    task_id=task_d["task_id"],
                    attempt_id=att_d["attempt_id"],
                    dispatch_id=att_d["dispatch_id"],
                    prompt=f"concurrent {label}",
                    workspace_path=str(self.root),
                    entrypoint="deepseek_harness_headless",
                    model_id="deepseek-v4.1-flash-1017",
                    effort="low",
                    estimated_cost=0.05,
                )
                results.append(r)
            finally:
                other_done.set()

        th1 = threading.Thread(target=worker, args=(t1, a1, "1"))
        th2 = threading.Thread(target=worker, args=(t2, a2, "2"))
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence",
                   return_value=self._receipt("session-conc-1")):
            th1.start()
            th2.start()
            th1.join(timeout=10)
            th2.join(timeout=10)

        outcomes = sorted(r["outcome"] for r in results)
        self.assertEqual(outcomes, ["COMPLETED", "GATE_BLOCKED"])
        blocked = next(r for r in results if r["outcome"] == "GATE_BLOCKED")
        self.assertEqual(blocked["gate"]["code"], "QUOTA_EXHAUSTED")
        self.assertEqual(len(started), 1)

        # 2. Webhook atomic reservation + duplicate dispatch_id dedup (across same AND separate store!)
        self.engine.fail_attempt(attempt_id=a1["attempt_id"], dispatch_id=a1["dispatch_id"], reason="cleanup", source="fixture")
        self.engine.fail_attempt(attempt_id=a2["attempt_id"], dispatch_id=a2["dispatch_id"], reason="cleanup", source="fixture")
        funded_gate = self._make_funded_budget_gate(balance_cny=5.0, name="budget_wh_uncertain")
        t_wh, a_wh = self._create_open_attempt(dispatch_id="dsh-wh-01", entrypoint="deepseek_harness_webhook")
        wh_file = self.root / "wh.trigger"
        adapter_wh = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
        )
        r_wh = adapter_wh.trigger_attempt(
            task_id=t_wh["task_id"],
            attempt_id=a_wh["attempt_id"],
            dispatch_id=a_wh["dispatch_id"],
            prompt="webhook work",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_webhook",
            model_id="deepseek-v4.1-flash-1017",
            effort=None,
            webhook_trigger_file=wh_file,
        )
        self.assertEqual(r_wh["outcome"], "TRIGGERED_WEBHOOK")
        self.assertEqual(r_wh["budget_state"], "reserved")
        self.assertTrue(wh_file.is_file())
        active_ids = {x["reservation_id"] for x in funded_gate.list_active_reservations()}
        self.assertIn(r_wh["reservation_id"], active_ids)

        # Duplicate dispatch_id on a DIFFERENT store sharing the same BudgetGate is suppressed & keeps reservation!
        other_store = DeepSeekWakeStore(self.root / "dsh_wake_other.sqlite3")
        adapter_other = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=other_store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
        )
        r_wh_dup = adapter_other.trigger_attempt(
            task_id=t_wh["task_id"],
            attempt_id=a_wh["attempt_id"],
            dispatch_id=a_wh["dispatch_id"],  # exact same (task_id, attempt_id, dispatch_id) on another store!
            prompt="duplicate dispatch_id",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_webhook",
            model_id="deepseek-v4.1-flash-1017",
            effort=None,
            webhook_trigger_file=wh_file,
        )
        self.assertEqual(r_wh_dup["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertFalse(r_wh_dup["dispatched"])
        self.assertIn(r_wh["reservation_id"], {x["reservation_id"] for x in funded_gate.list_active_reservations()})
        self.engine.fail_attempt(attempt_id=a_wh["attempt_id"], dispatch_id=a_wh["dispatch_id"], reason="cleanup", source="fixture")

        # 3. Explicit pre-launch failure (explicit no-start receipt) RELEASES reservation!
        t_spawn, a_spawn = self._create_open_attempt(dispatch_id="dsh-spawn-fail-01")
        def fail_spawn(*args, **kwargs):
            raise RunnerNotStarted("dsh not found at exec time")

        adapter_spawn = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=fail_spawn,
        )
        r_spawn = adapter_spawn.trigger_attempt(
            task_id=t_spawn["task_id"],
            attempt_id=a_spawn["attempt_id"],
            dispatch_id=a_spawn["dispatch_id"],
            prompt="spawn fail",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(r_spawn["outcome"], "FAILED_NOT_STARTED")
        self.assertEqual(r_spawn["budget_state"], "released")
        self.assertNotIn(r_spawn["reservation_id"], {x["reservation_id"] for x in funded_gate.list_active_reservations()})
        self.engine.fail_attempt(attempt_id=a_spawn["attempt_id"], dispatch_id=a_spawn["dispatch_id"], reason="cleanup", source="fixture")

        # 4. Uncertain state (TimeoutExpired & non-zero exit) KEEPS reservation (NEVER mis-releases!)
        t_to, a_to = self._create_open_attempt(dispatch_id="dsh-timeout-01")
        def timeout_runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)

        adapter_to = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=timeout_runner,
        )
        r_to = adapter_to.trigger_attempt(
            task_id=t_to["task_id"],
            attempt_id=a_to["attempt_id"],
            dispatch_id=a_to["dispatch_id"],
            prompt="timeout run",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(r_to["outcome"], "UNCERTAIN")
        self.assertEqual(r_to["budget_state"], "reserved")
        self.assertIn(r_to["reservation_id"], {x["reservation_id"] for x in funded_gate.list_active_reservations()})

        # Restart reconciliation also preserves the uncertain reservation without releasing or relaunching
        reconciled = adapter_to.reconcile_after_restart()
        to_rec = next(x for x in reconciled if x["launch"]["attempt_id"] == a_to["attempt_id"])
        self.assertFalse(to_rec["relaunched"])
        self.assertTrue(to_rec["budget_reservation_preserved"])
        self.assertIn(r_to["reservation_id"], {x["reservation_id"] for x in funded_gate.list_active_reservations()})
        self.engine.fail_attempt(attempt_id=a_to["attempt_id"], dispatch_id=a_to["dispatch_id"], reason="cleanup", source="fixture")

        # 5. Non-zero exit (rc=1) is also uncertain and MUST keep reservation (never mis-release!)
        t_nz, a_nz = self._create_open_attempt(dispatch_id="dsh-nonzero-01")
        adapter_nz = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient error"),
        )
        r_nz = adapter_nz.trigger_attempt(
            task_id=t_nz["task_id"],
            attempt_id=a_nz["attempt_id"],
            dispatch_id=a_nz["dispatch_id"],
            prompt="nonzero exit",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(r_nz["outcome"], "UNCERTAIN")
        self.assertEqual(r_nz["budget_state"], "reserved")
        self.assertIn(r_nz["reservation_id"], {x["reservation_id"] for x in funded_gate.list_active_reservations()})

    def test_green_quota_rejects_invalid_and_non_launchable_attempts_without_reserving_budget(self) -> None:
        self._enable_deepseek_pool_in_fixture(max_slots=2)
        funded_gate = self._make_funded_budget_gate(balance_cny=5.0, name="budget_attempt_guard")
        called = []
        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: called.append(a),
        )
        task, att = self._create_open_attempt(dispatch_id="dsh-state-guard-01")
        wh_file = self.root / "wh-state-guard.trigger"

        # 1. Empty, whitespace-only, missing attempt / wrong task_id / wrong dispatch_id -> rejected BEFORE BudgetGate.reserve (0 reservations!)
        for tid_arg, aid_arg, did_arg in (
            (task["task_id"], "", "dsh-state-guard-01"),
            (task["task_id"], "   ", "dsh-state-guard-01"),
            ("", att["attempt_id"], att["dispatch_id"]),
            (task["task_id"], att["attempt_id"], "  "),
            (task["task_id"], "att-missing-999", "dsh-state-guard-01"),
            ("wrong-task-id", att["attempt_id"], att["dispatch_id"]),
            (task["task_id"], att["attempt_id"], "wrong-dispatch-id"),
        ):
            r = adapter.trigger_attempt(
                task_id=tid_arg,
                attempt_id=aid_arg,
                dispatch_id=did_arg,
                prompt="should not reserve",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_headless",
                model_id="deepseek-v4.1-flash-1017",
                effort="low",
            )
            self.assertEqual(r["outcome"], "GATE_BLOCKED")
            self.assertEqual(r["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
            self.assertFalse(r["dispatched"])
            r_wh_empty = adapter.trigger_attempt(
                task_id=tid_arg,
                attempt_id=aid_arg,
                dispatch_id=did_arg,
                prompt="should not reserve webhook",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_webhook",
                model_id="deepseek-v4.1-flash-1017",
                effort=None,
                webhook_trigger_file=wh_file,
            )
            self.assertEqual(r_wh_empty["outcome"], "GATE_BLOCKED")
            self.assertEqual(r_wh_empty["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
            self.assertFalse(r_wh_empty["dispatched"])

        # Standalone read-only gate check without attempt_id still works for pool inspection
        ro_gate = adapter.check_cash_pool_gate(task_id=task["task_id"], execution_id="ro-check-01")
        self.assertTrue(ro_gate["allowed"])

        # 2. Wrong pool (gemini) -> rejected BEFORE BudgetGate.reserve
        with self.engine._tx() as conn:
            conn.execute("UPDATE attempts SET pool_id='gemini' WHERE attempt_id=?", (att["attempt_id"],))
        r_pool = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att["attempt_id"],
            dispatch_id=att["dispatch_id"],
            prompt="wrong pool",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_webhook",
            model_id="deepseek-v4.1-flash-1017",
            effort=None,
            webhook_trigger_file=wh_file,
        )
        self.assertEqual(r_pool["outcome"], "GATE_BLOCKED")
        self.assertEqual(r_pool["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
        with self.engine._tx() as conn:
            conn.execute("UPDATE attempts SET pool_id='deepseek' WHERE attempt_id=?", (att["attempt_id"],))

        # 3. Non-launchable states (RECONCILING, SUBMITTED, FAILED, CANCELLED, VERIFIED) -> rejected for BOTH headless & webhook!
        for bad_status in ("RECONCILING", "SUBMITTED", "FAILED", "CANCELLED", "VERIFIED"):
            with self.engine._tx() as conn:
                conn.execute("UPDATE attempts SET status=? WHERE attempt_id=?", (bad_status, att["attempt_id"]))
            r_hl = adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt=f"headless {bad_status}",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_headless",
                model_id="deepseek-v4.1-flash-1017",
                effort="low",
            )
            r_wh = adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt=f"webhook {bad_status}",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_webhook",
                model_id="deepseek-v4.1-flash-1017",
                effort=None,
                webhook_trigger_file=wh_file,
            )
            self.assertEqual(r_hl["outcome"], "GATE_BLOCKED")
            self.assertEqual(r_hl["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")
            self.assertEqual(r_wh["outcome"], "GATE_BLOCKED")
            self.assertEqual(r_wh["gate"]["code"], "ATTEMPT_NOT_LAUNCHABLE")

        self.assertEqual(len(called), 0)
        self.assertFalse(wh_file.exists())
        self.assertEqual(funded_gate.list_active_reservations(), [])
        self.assertEqual(funded_gate.budget_view()["pools"]["deepseek"]["reserved"], 0.0)

    def test_unsupported_entrypoint_and_effort_combinations_rejected_without_silent_downgrade(self) -> None:
        self._enable_deepseek_pool_in_fixture()
        funded_gate = self._make_funded_budget_gate(balance_cny=5.0, name="budget_unsup")
        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
        )
        task, att = self._create_open_attempt(dispatch_id="dsh-unsup-01")

        # 1. Webhook does NOT support explicit reasoning effort -> rejected (never silently dropped!)
        with self.assertRaises(EngineError) as ctx_eff:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_webhook",
                model_id="deepseek-v4.1-flash-1017",
                effort="high",
            )
        self.assertEqual(ctx_eff.exception.code, "CAPABILITY_UNSUPPORTED")

        # 2. Webhook does NOT support resuming existing session -> rejected
        with self.assertRaises(EngineError) as ctx_res:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_webhook",
                model_id="deepseek-v4.1-flash-1017",
                effort=None,
                resume_session_id="session-old-1",
            )
        self.assertEqual(ctx_res.exception.code, "CAPABILITY_UNSUPPORTED")

        # 3. Headless rejects unsupported effort `ultra` on deepseek-v4.1-flash-1017
        with self.assertRaises(EngineError) as ctx_ultra:
            adapter.trigger_attempt(
                task_id=task["task_id"],
                attempt_id=att["attempt_id"],
                dispatch_id=att["dispatch_id"],
                prompt="test",
                workspace_path=str(self.root),
                entrypoint="deepseek_harness_headless",
                model_id="deepseek-v4.1-flash-1017",
                effort="ultra",
            )
        self.assertEqual(ctx_ultra.exception.code, "UNSUPPORTED_EFFORT_FOR_ENTRYPOINT")

    @unittest.skipUnless(zstd_decompression_available(), "requires zstd decompression support")
    def test_trigger_dedup_crash_reconcile_param_evidence_and_effort_switch_handoff(self) -> None:
        self._enable_deepseek_pool_in_fixture()
        run_cmds: list[list[str]] = []
        observed_child_envs: list[dict] = []
        creds_during_spawn: list[int] = []

        def fake_runner(cmd, **kwargs):
            run_cmds.append(list(cmd))
            observed_child_envs.append(dict(kwargs.get("env") or {}))
            # Verify NO runner stop credential has been issued yet or passed into child cmd/env/patch!
            with self.engine._lock:
                cred_count = self.engine._conn.execute("SELECT COUNT(*) FROM runner_stop_credentials").fetchone()[0]
            creds_during_spawn.append(int(cred_count))
            # Inspect the generated --patch overlay YAML before returning
            patch_idx = cmd.index("--patch") + 1
            patch_raw = Path(cmd[patch_idx]).read_text(encoding="utf-8")
            self.assertNotIn("meow_adapter_", " ".join(str(x) for x in cmd))
            self.assertNotIn("meow_adapter_", patch_raw)
            self.assertNotIn("meow_adapter_", json.dumps(kwargs.get("env") or {}))
            patch_data = json.loads(patch_raw)
            eff = patch_data[0]["config"]["reasoningEffort"]
            sid = f"session-dsh-fix-{len(run_cmds)}"
            sess_file = self.sessions_dir / "ws-test" / sid / "session.v4.jsonl.zstd"
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            sess_file.write_bytes(
                _compress_zstd_events(
                    {
                        "type": "model/selection",
                        "seq": 10,
                        "time": 1796600000000,
                        "data": {"provider": "deepseek-account", "model": "deepseek-flash", "reasoningEffort": eff},
                    },
                    {
                        "type": "model/usage",
                        "seq": 11,
                        "time": 1796600000500,
                        "data": {"cost_cny": 0.023},
                    },
                    {
                        "type": "assistant/message",
                        "seq": 12,
                        "time": 1796600001000,
                        "data": {
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "reasoning", "text": "PRIVATE_DSH_THOUGHT_NEVER_EXTRACTED"},
                                    {"type": "text", "text": "done"},
                                ],
                            }
                        },
                    },
                )
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"sessionId": sid}) + "\n", stderr="")

        funded_gate = self._make_funded_budget_gate(balance_cny=5.0, name="budget_handoff")
        adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=self.store,
            budget_gate=funded_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=self.sessions_dir,
            runner=fake_runner,
        )

        # 1. Trigger Attempt 1 at effort=low -> succeeds, extracts real zstd model/selection, zero raw reasoning!
        task, att1 = self._create_open_attempt(effort="low", dispatch_id="dsh-run-01")
        r1 = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            prompt="Phase 1 work",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(r1["outcome"], "COMPLETED")
        self.assertEqual(r1["external_session_id"], "session-dsh-fix-1")
        self.assertEqual(r1["param_verification"]["status"], "MATCHED")
        self.assertEqual(r1["param_evidence"]["observed_model"], "deepseek-flash")
        self.assertEqual(r1["param_evidence"]["observed_effort"], "low")
        self.assertEqual(r1["budget_state"], "committed")
        self.assertAlmostEqual(r1["budget_commit"]["actual_cost"], 0.023, places=6)
        self.assertNotIn("PRIVATE_DSH_THOUGHT_NEVER_EXTRACTED", json.dumps(r1))
        # Runner stop credential is NOT issued before child exit and NEVER enters child cmd/env/patch or return payload
        self.assertEqual(creds_during_spawn[0], 0)
        self.assertNotIn("meow_adapter_", json.dumps(r1))
        self.assertEqual(r1["stop_confirmation"]["verified_by"], "deepseek_harness_adapter")
        self.assertTrue(r1["stop_confirmation"]["credential_id"].startswith("rsc-"))

        # 2. Duplicate trigger for same (task_id, attempt_id) is suppressed (persistent at-most-once guard!)
        dup = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att1["attempt_id"],
            dispatch_id=att1["dispatch_id"],
            prompt="Phase 1 work",
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="low",
        )
        self.assertEqual(dup["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertFalse(dup["dispatched"])
        self.assertEqual(len(run_cmds), 1)

        # 3. Crash/restart mid-execution simulation -> reconcile_after_restart holds RECONCILING & NEVER relaunches!
        task2, att2 = self._create_open_attempt(effort="low", dispatch_id="dsh-crash-01")
        self.store.reserve(
            task_id=task2["task_id"],
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            entrypoint="deepseek_harness_headless",
            requested_model="deepseek-v4.1-flash-1017",
            requested_effort="low",
        )
        rec_list = adapter.reconcile_after_restart()
        self.assertEqual(len(rec_list), 1)
        self.assertFalse(rec_list[0]["relaunched"])
        self.assertEqual(rec_list[0]["attempt_status"], "RECONCILING")
        self.assertEqual(self.engine.get_attempt(att2["attempt_id"])["status"], "RECONCILING")
        # Release task2's reconciled attempt so task1 can acquire the single deepseek slot for handoff
        self.engine.fail_attempt(
            attempt_id=att2["attempt_id"],
            dispatch_id=att2["dispatch_id"],
            reason="crash fixture reconciled & closed",
            source="fixture",
        )

        # 4. Handoff Attempt 1 (low -> medium) into a brand-new session after reconciling Attempt 1
        ho_req = self.engine.request_handoff(
            actor="owner",
            task_id=task["task_id"],
            from_attempt_id=att1["attempt_id"],
            trigger_reason="MODEL_OR_EFFORT_SWITCH",
            trigger_detail="切换档位 low -> medium 并交接至新会话",
            verified_progress=["阶段 1 已完成并通过夹具检查"],
            evidence_refs=[r1["param_evidence"]["evidence_ref"]],
            todos=["以 medium 档位复核并回报"],
            next_step="确认仓库 SHA base1111 后完成阶段 2",
            requested_model="deepseek-v4.1-flash-1017",
            requested_effort="medium",
            requested_client_entrypoint="deepseek_harness_headless",
        )
        self.assertEqual(ho_req["handoff"]["status"], "PENDING_RECONCILE")
        self.assertIsNotNone(r1["stop_confirmation"])
        self.assertTrue(r1["stop_confirmation"]["confirmed"])
        self.engine.reconcile_handoff_source(
            actor="owner",
            handoff_id=ho_req["handoff"]["handoff_id"],
            resolution="CANCELLED_SAFE_CHECKPOINT",
            reason="phase 1 checkpoint confirmed",
            candidate_commit_sha="base1111",
            stop_evidence_event_id=r1["stop_confirmation"]["stop_evidence_event_id"],
        )
        resumed = self.engine.resume_handoff(
            actor="owner",
            handoff_id=ho_req["handoff"]["handoff_id"],
            dispatch_id="dsh-handoff-resume-01",
            confirmed_repo_sha="base1111",
            model="deepseek-v4.1-flash-1017",
            effort="medium",
            client_entrypoint="deepseek_harness_headless",
            to_external_session_ref="session-dsh-fix-2",
            allow_standby_model=True,
        )
        att_new = resumed["attempt"]
        recovery_prompt = build_handoff_recovery_prompt(resumed["handoff"])
        self.assertIn("base1111", recovery_prompt)
        r2 = adapter.trigger_attempt(
            task_id=task["task_id"],
            attempt_id=att_new["attempt_id"],
            dispatch_id=att_new["dispatch_id"],
            prompt=recovery_prompt,
            workspace_path=str(self.root),
            entrypoint="deepseek_harness_headless",
            model_id="deepseek-v4.1-flash-1017",
            effort="medium",
        )
        self.assertEqual(r2["outcome"], "COMPLETED")
        self.assertEqual(r2["external_session_id"], "session-dsh-fix-2")
        self.assertEqual(r2["param_verification"]["status"], "MATCHED")
        self.assertEqual(r2["param_evidence"]["observed_effort"], "medium")

    def test_wake_readiness_probe_mjs_parses_structured_trigger_and_rejects_effort(self) -> None:
        probe = Path(__file__).resolve().parents[1] / "integrations" / "deepseek" / "wake-readiness-probe.mjs"
        script = (
            f"import {{ apply, parseTriggerPayload }} from {json.dumps(probe.as_uri())};\n"
            "apply(new Proxy({}, {get() { throw new Error('disabled plugin accessed a live API'); }}));\n"
            "const a = parseTriggerPayload('0123456789abcdef0123456789abcdef');\n"
            "const b = parseTriggerPayload(JSON.stringify({task_id:'0123456789abcdef0123456789abcdef', attempt_id:'att-1', effort:'high'}));\n"
            "const c = parseTriggerPayload(JSON.stringify({task_id:'0123456789abcdef0123456789abcdef', attempt_id:'att-2', provider:'deepseek-account', model:'deepseek-flash'}));\n"
            "console.log(JSON.stringify({a, b, c}));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["a"]["taskId"], "0123456789abcdef0123456789abcdef")
        self.assertTrue(out["b"]["rejected"])
        self.assertEqual(out["b"]["code"], "CAPABILITY_UNSUPPORTED")
        self.assertEqual(out["c"]["dedupKey"], "0123456789abcdef0123456789abcdef:att-2")
        self.assertEqual(out["c"]["model"], "deepseek-flash")


class ControlledDeepSeekLaunchTests(unittest.TestCase):
    """In-process supplier only. Exercises the pre-existing isolated runner seam."""

    model = "deepseek-v4.1-flash-1017"
    sid = "external-fixture-session"
    account = "fixture-identity"
    token = "fixture-session-generation-a"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.workspace = self.root / "attempt"
        self.workspace.mkdir()
        self.other = self.root / "different"
        self.other.mkdir()
        policy = dict(enable_deepseek_dispatch=True, expected_pool_accounts={"deepseek": self.account},
                      agy_brain_dir=self.root / "empty")
        self.engine = V1ControlEngine(self.root / "engine.sqlite", **policy)
        self.addCleanup(self.engine.close)
        self.engine.set_pool_state(pool_id="deepseek", availability="AVAILABLE", max_slots=1, ttl_seconds=300)
        self.task = self.engine.create_task(actor="owner", objective="Synthetic offline launch")
        snapshot = self.root / "wallet.json"
        write_signed_observations(snapshot, {"deepseek": {
            "source": "collector:deepseek_wallet", "balance_cny": 1.0,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }}, TEST_COLLECTOR_SECRET)
        self.gate = BudgetGate(self.root / "budget.sqlite", snapshot, collector_secret=TEST_COLLECTOR_SECRET)
        self.addCleanup(self.gate.close)
        self.adapter = DeepSeekHarnessAdapter(
            engine=self.engine, state_store=DeepSeekWakeStore(self.root / "wake.sqlite"),
            budget_gate=self.gate, dsh_bin="in-process.invalid", sessions_dir=self.root / "sessions",
            runner=self.fake_runner,
        )
        self.calls = []
        self.mode = "ok"

    def admit(self, bound=False, **session_changes):
        sid = None
        if bound:
            session = dict(adapter_id="deepseek_harness_adapter", external_session_ref=self.sid,
                           provider_account_ref=self.account, requested_model=self.model, verified_model=self.model,
                           requested_effort="low", verified_effort="low", trust_level="L3", session_token=self.token)
            sid = self.engine.bind_session(**{**session, **session_changes})["session_id"]
        dispatch = dict(task_id=self.task["task_id"], dispatch_id="fixture-launch-01",
                        workspace_path=str(self.workspace), model=self.model, effort="low", session_id=sid)
        att = self.engine.dispatch_attempt(actor="owner", **dispatch)["attempt"]
        self.args = {k: att[k] for k in ("task_id", "attempt_id", "dispatch_id", "workspace_path")}
        self.args.update(prompt="fixture", model_id=self.model)
        if bound:
            self.args.update(resume_session_id=self.sid, session_token=self.token)
        return sid

    def fake_runner(self, cmd, **kwargs):
        if self.mode == "not-started":
            raise RunnerNotStarted("synthetic transport did not start")
        patch_path = Path(cmd[cmd.index("--patch") + 1])
        route = json.loads(patch_path.read_text(encoding="utf-8"))[0]["config"]
        self.calls.append((route, kwargs["cwd"], list(cmd)))
        if self.mode == "lost":
            raise TimeoutError("lost after synthetic handoff")
        if hasattr(self, "events"):
            self.write_transcript(self.events)
        event = json.dumps({"sessionId": self.sid}) + "\n"
        other = json.dumps({"sessionId": "other-session"}) + "\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=event + (other if self.mode == "mixed" else event))

    def assert_denied(self, code, **changes):
        result = self.adapter.trigger_attempt(**{**self.args, **changes})
        self.assertEqual((result["outcome"], result["gate"]["code"]), ("GATE_BLOCKED", code))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.gate.list_active_reservations(), [])

    def test_cross_binding_and_unapproved_route_denied_before_reservation(self):
        self.admit()
        for key in ("task_id", "attempt_id", "dispatch_id"):
            self.assert_denied("ATTEMPT_NOT_LAUNCHABLE", **{key: "different-id"})
        for path in ("", ".", str(self.other)):
            self.assert_denied("WORKSPACE_MISMATCH", workspace_path=path)
        self.assert_denied("SESSION_MISMATCH", resume_session_id=self.sid)
        with patch.dict("meowteam.v1.deepseek_adapter.DSH_MODEL_MAP",
                        {self.model: ("deepseek-official", "deepseek-flash")}):
            self.assert_denied("ATTEMPT_PARAMETER_MISMATCH")
        self.assertIsNone(self.adapter.store.get_by_dispatch(dispatch_id=self.args["dispatch_id"]))

    def test_session_external_id_generation_and_loss_blocked(self):
        sid = self.admit(bound=True)
        self.assert_denied("SESSION_MISMATCH", resume_session_id="another-session")
        self.assert_denied("SESSION_MISMATCH", session_token="fixture-session-generation-b")
        self.assert_denied("SESSION_MISMATCH", session_token=None)
        self.engine.mark_session_lost(session_id=sid, reason="fixture")
        self.assert_denied("SESSION_MISMATCH")

    def test_expired_session_denied(self):
        self.admit(bound=True, token_ttl_seconds=-1)
        self.assert_denied("SESSION_MISMATCH")

    def test_session_pinned_to_wrong_account_denied(self):
        self.admit(bound=True, provider_account_ref="other-fixture-account")
        self.assert_denied("SESSION_MISMATCH")

    def test_session_revoked_during_claim_blocks_before_send(self):
        sid = self.admit(bound=True)
        consume = self.gate.consume_launch

        def revoke(*args, **kwargs):
            claim = consume(*args, **kwargs)
            self.engine.mark_session_lost(session_id=sid, reason="fixture")
            return claim
        with patch.object(self.gate, "consume_launch", side_effect=revoke):
            self.assert_denied("SESSION_MISMATCH")

    def test_idempotency_key_cannot_replay_on_another_session(self):
        self.admit(bound=True)
        with self.assertRaises(EngineError) as denied:
            self.engine.dispatch_attempt(actor="owner", task_id=self.task["task_id"], model=self.model,
                workspace_path=str(self.workspace), dispatch_id=self.args["dispatch_id"], session_id="other")
        self.assertEqual(denied.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.gate.list_active_reservations(), [])

    def test_directory_change_during_claim_releases_before_handoff(self):
        self.admit()
        consume = self.gate.consume_launch

        def changed(*args, **kwargs):
            claim = consume(*args, **kwargs)
            self.engine.set_attempt_workspace(attempt_id=self.args["attempt_id"],
                dispatch_id=self.args["dispatch_id"], workspace_path=str(self.other))
            return claim
        with patch.object(self.gate, "consume_launch", side_effect=changed):
            self.assert_denied("WORKSPACE_MISMATCH")

    def test_expiry_between_claim_and_send_releases_without_a_request(self):
        self.admit()
        consume = self.gate.consume_launch

        def delay(*args, **kwargs):
            claim = consume(*args, **kwargs)
            self.gate._clock = lambda: claim["expires_at"]
            return claim
        with patch.object(self.gate, "consume_launch", side_effect=delay):
            self.assert_denied("QUOTA_EXPIRED")

    def test_bound_resume_passes_only_the_external_id_and_cannot_settle_accumulated_history(self):
        self.admit(bound=True)
        receipt = DeepSeekAdapterFixtureTests._receipt(self.sid)
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=receipt):
            result = self.adapter.trigger_attempt(**self.args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertEqual(len(self.calls), 1)
        route, cwd, cmd = self.calls[0]
        self.assertEqual((route["provider"], route["model"], cwd), ("deepseek-account", "deepseek-flash", str(self.workspace)))
        self.assertEqual(cmd[cmd.index("--session-id") + 1], self.sid)
        self.assertNotIn(self.token, str((cmd, result)))
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    def test_not_started_and_lost_after_send_are_distinct_after_restart(self):
        self.admit()
        self.mode = "not-started"
        result = self.adapter.trigger_attempt(**self.args)
        self.assertEqual((result["outcome"], self.calls), ("FAILED_NOT_STARTED", []))
        self.assertEqual(self.gate.list_active_reservations(), [])
        self.engine.fail_attempt(attempt_id=self.args["attempt_id"], dispatch_id=self.args["dispatch_id"],
                                 source="fixture", reason="did not start")
        retry = self.engine.dispatch_attempt(actor="owner", task_id=self.task["task_id"], model=self.model,
                    workspace_path=str(self.workspace), dispatch_id="fixture-launch-02")["attempt"]
        self.args.update(attempt_id=retry["attempt_id"], dispatch_id=retry["dispatch_id"])
        self.mode = "lost"
        self.assertEqual(self.adapter.trigger_attempt(**self.args)["outcome"], "UNCERTAIN")
        self.assertEqual(self.adapter.trigger_attempt(**self.args)["outcome"], "SUPPRESSED_DUPLICATE")
        self.adapter.store = DeepSeekWakeStore(self.root / "wake.sqlite")
        self.assertFalse(self.adapter.reconcile_after_restart()[0]["relaunched"])
        self.assertEqual(self.adapter.reconcile_after_restart(), [])
        self.assertFalse(self.adapter.trigger_attempt(**self.args)["dispatched"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    def test_conflicting_output_never_selects_a_foreign_session(self):
        self.admit()
        self.mode = "mixed"
        result = self.adapter.trigger_attempt(**self.args)
        self.assertEqual((result["outcome"], result["external_session_id"]), ("UNCERTAIN", ""))
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    def test_wrong_observed_model_does_not_commit_or_retry(self):
        self.admit()
        receipt = DeepSeekAdapterFixtureTests._receipt(self.sid, observed_model="unexpected-model")
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=receipt):
            result = self.adapter.trigger_attempt(**self.args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertIsNone(result["budget_commit"])
        self.assertEqual(self.adapter.trigger_attempt(**self.args)["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    def test_clean_exit_without_cost_is_not_settled_at_estimate(self):
        self.admit()
        receipt = DeepSeekAdapterFixtureTests._receipt(self.sid, observed_cost_cny=None)
        with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=receipt):
            result = self.adapter.trigger_attempt(**self.args)
        self.assertEqual(result["outcome"], "UNCERTAIN")
        self.assertIsNone(result["budget_commit"])
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    def write_transcript(self, events):
        path = self.adapter.sessions_dir / self.sid / "session.v4.jsonl.zstd"
        path.parent.mkdir(parents=True)
        path.write_bytes(_compress_zstd_events(*events))
        return path

    @staticmethod
    def usage_events():
        selection = {"type": "model/selection", "seq": 1, "data": {
            "provider": "deepseek-account", "model": "deepseek-flash", "reasoningEffort": "low"}}
        usage = {"type": "model/usage", "seq": 2, "data": {"cost_cny": 0.03}}
        return selection, usage

    @unittest.skipUnless(zstd_decompression_available(), "requires zstd decompression support")
    def test_old_session_cannot_settle_new_launch(self):
        self.admit()
        path = self.write_transcript(self.usage_events())
        import os
        os.utime(path, (1, 1))
        self.assertEqual(self.adapter.trigger_attempt(**self.args)["outcome"], "UNCERTAIN")
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    @unittest.skipUnless(zstd_decompression_available(), "requires zstd decompression support")
    def test_conflicting_usage_for_same_event_does_not_settle(self):
        self.admit()
        selection, usage = self.usage_events()
        self.events = (selection, usage, {**usage, "data": {"cost_cny": 0.01}})
        self.assertEqual(self.adapter.trigger_attempt(**self.args)["outcome"], "UNCERTAIN")
        self.assertEqual(len(self.gate.list_active_reservations()), 1)

    @unittest.skipUnless(zstd_decompression_available(), "requires zstd decompression support")
    def test_repeated_identical_session_and_usage_events_settle_just_once(self):
        self.admit()
        selection, usage = self.usage_events()
        self.events = (selection, selection, usage, usage)
        result = self.adapter.trigger_attempt(**self.args)
        self.assertEqual(result["outcome"], "COMPLETED")
        self.assertEqual(result["budget_commit"]["actual_cost"], 0.03)
        self.assertEqual(self.adapter.trigger_attempt(**self.args)["outcome"], "SUPPRESSED_DUPLICATE")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.gate.list_active_reservations(), [])


if __name__ == "__main__":
    unittest.main()
