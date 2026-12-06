"""Automated tests for Issue #11 server-side Budget Gate (isolated temporary SQLite only)."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.__main__ import COLLECTOR_SECRET_ENV, load_collector_secret, main as cli_main
from meowteam.budget import BudgetGate
from meowteam.protocol import AGENTS, Config, Report, Finding, TaskInput
from meowteam.quota_center import write_signed_observations
from meowteam.server import build_app
from meowteam.store import Problem, Store

TEST_COLLECTOR_SECRET = b"test-only-budget-gate-secret"


def _write_obs(path: Path, payload: dict, *, signed: bool = True,
               secret: bytes = TEST_COLLECTOR_SECRET) -> None:
    if signed:
        write_signed_observations(path, payload, secret)
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _fresh_obs(*, now: datetime | None = None, gemini_pct: float = 80.0,
               claude_pct: float = 80.0, deepseek_cny: float = 50.0,
               codex_pct: float = 80.0, include_json_account_evidence: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    iso = now.isoformat()
    antigravity_row = {
        "checked_at": iso,
        "source": "collector:antigravity_usage",
        "five_hour_pct": claude_pct,
        "weekly_pct": claude_pct,
    }
    if include_json_account_evidence:
        antigravity_row["account_evidence"] = {
            "verified": True,
            "account_id": "forged-json-claim",
            "members": ["claude", "gpt"],
        }
    return {
        "gemini": {
            "checked_at": iso,
            "source": "collector:antigravity_usage",
            "five_hour_pct": gemini_pct,
            "weekly_pct": gemini_pct,
        },
        "antigravity_claude_gpt": antigravity_row,
        "deepseek": {
            "checked_at": iso,
            "source": "collector:deepseek_wallet",
            "balance_cny": deepseek_cny,
            "today_cny": 0.0,
        },
        "work_codex": {
            "checked_at": iso,
            "source": "collector:openai_usage",
            "five_hour_pct": codex_pct,
            "weekly_pct": codex_pct,
        },
    }


def _task_input(assignee: str = "gemini-neon", **extra) -> TaskInput:
    base = {
        "objective": "Budget gate test task",
        "context": "Synthetic unit test only",
        "acceptance_criteria": ["Verify gate behavior"],
        "assignee": assignee,
    }
    base.update(extra)
    return TaskInput(**base)


class BudgetGateUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obs_path = self.root / "quota_observations.json"
        self.db_path = self.root / "budget.sqlite3"

    def make_gate(self, config: dict | None = None, *,
                  collector_secret: bytes | None = TEST_COLLECTOR_SECRET) -> BudgetGate:
        gate = BudgetGate(
            self.db_path, self.obs_path, config=config, collector_secret=collector_secret,
        )
        self.addCleanup(gate.close)
        return gate

    def test_fail_closed_unknown_unverified_stale_and_exhausted(self):
        gate = self.make_gate()

        # 1. Missing observations file -> QUOTA_UNKNOWN
        r_missing = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_missing["allow"])
        self.assertEqual(r_missing["code"], "QUOTA_UNKNOWN")

        # 2a. Raw unsigned JSON with registered collector source MUST be rejected (QUOTA_UNVERIFIED)
        now = datetime.now(timezone.utc)
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": now.isoformat(),
                "source": "collector:antigravity_usage",
                "five_hour_pct": 90,
                "weekly_pct": 90,
            }
        }, signed=False)
        r_unsigned = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_unsigned["allow"])
        self.assertEqual(r_unsigned["code"], "QUOTA_UNVERIFIED")

        # 2b. Wrong-secret forged signature MUST be rejected (QUOTA_UNVERIFIED)
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": now.isoformat(),
                "source": "collector:antigravity_usage",
                "five_hour_pct": 90,
                "weekly_pct": 90,
            }
        }, signed=True, secret=b"attacker-wrong-secret")
        r_forged = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_forged["allow"])
        self.assertEqual(r_forged["code"], "QUOTA_UNVERIFIED")

        # 2c. Arbitrary, manual, or fixture sources even if signed MUST be rejected (QUOTA_UNVERIFIED)
        for bad_source in ("self_reported", "arbitrary-collector", "manual:owner", "fixture:antigravity"):
            _write_obs(self.obs_path, {
                "gemini": {
                    "checked_at": now.isoformat(),
                    "source": bad_source,
                    "five_hour_pct": 90,
                    "weekly_pct": 90,
                }
            })
            r_unverified = gate.preflight(assignee="gemini-neon")
            self.assertFalse(r_unverified["allow"], f"source {bad_source!r} must be rejected")
            self.assertEqual(r_unverified["code"], "QUOTA_UNVERIFIED")

        # 3. Stale (>900s) -> QUOTA_STALE
        stale_ts = (now - timedelta(seconds=1200)).isoformat()
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": stale_ts,
                "source": "collector:antigravity_usage",
                "five_hour_pct": 90,
                "weekly_pct": 90,
            }
        })
        r_stale = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_stale["allow"])
        self.assertEqual(r_stale["code"], "QUOTA_STALE")

        # 4. Expired via explicit expires_at -> QUOTA_STALE
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": (now - timedelta(seconds=30)).isoformat(),
                "expires_at": (now - timedelta(seconds=5)).isoformat(),
                "source": "collector:antigravity_usage",
                "five_hour_pct": 90,
                "weekly_pct": 90,
            }
        })
        r_exp = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_exp["allow"])
        self.assertEqual(r_exp["code"], "QUOTA_STALE")

        # 5. Exhausted -> QUOTA_EXHAUSTED
        _write_obs(self.obs_path, _fresh_obs(gemini_pct=0.0))
        r_zero = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_zero["allow"])
        self.assertEqual(r_zero["code"], "QUOTA_EXHAUSTED")

    def test_missing_required_windows_and_invalid_ttl_fail_closed(self):
        """B3: missing five_hour_pct or weekly_pct, or invalid ttl_seconds/expires_at must fail closed."""
        gate = self.make_gate()
        now = datetime.now(timezone.utc).isoformat()

        # Missing weekly_pct -> QUOTA_UNKNOWN (never silently accept five_hour_pct alone)
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": now,
                "source": "collector:antigravity_usage",
                "five_hour_pct": 90,
            }
        })
        r_no_weekly = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_no_weekly["allow"])
        self.assertEqual(r_no_weekly["code"], "QUOTA_UNKNOWN")

        # Missing five_hour_pct -> QUOTA_UNKNOWN
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": now,
                "source": "collector:antigravity_usage",
                "weekly_pct": 90,
            }
        })
        r_no_5h = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_no_5h["allow"])
        self.assertEqual(r_no_5h["code"], "QUOTA_UNKNOWN")

        # Explicit but invalid ttl_seconds (0, negative, string, bool, >900) -> CONFIG_INVALID (no 900s fallback)
        for bad_ttl in (0, -10, "900", True, 901, 3600, None):
            _write_obs(self.obs_path, {
                "gemini": {
                    "checked_at": now,
                    "source": "collector:antigravity_usage",
                    "five_hour_pct": 90,
                    "weekly_pct": 90,
                    "ttl_seconds": bad_ttl,
                }
            })
            r_ttl = gate.preflight(assignee="gemini-neon")
            self.assertFalse(r_ttl["allow"], f"ttl_seconds={bad_ttl!r} must fail closed")
            self.assertEqual(r_ttl["code"], "CONFIG_INVALID")

        # Explicit but malformed expires_at -> CONFIG_INVALID
        for bad_exp in ("", "not-a-timestamp", 12345, "2026-12-06T12:00:00"):
            _write_obs(self.obs_path, {
                "gemini": {
                    "checked_at": now,
                    "source": "collector:antigravity_usage",
                    "five_hour_pct": 90,
                    "weekly_pct": 90,
                    "expires_at": bad_exp,
                }
            })
            r_exp = gate.preflight(assignee="gemini-neon")
            self.assertFalse(r_exp["allow"], f"expires_at={bad_exp!r} must fail closed")
            self.assertEqual(r_exp["code"], "CONFIG_INVALID")

    def test_shared_gemini_pool_accounting(self):
        _write_obs(self.obs_path, _fresh_obs(gemini_pct=2.0))
        # Explicitly enable gemini-hydrogen only inside this isolated pool-math unit test
        gate = self.make_gate(config={"assignees": {"gemini-hydrogen": True}})

        r1 = gate.reserve(assignee="gemini-neon", execution_id="exec-1", estimated_cost=1.0)
        self.assertTrue(r1["allow"])
        self.assertEqual(r1["pool"], "gemini")

        r2 = gate.reserve(assignee="gemini-hydrogen", execution_id="exec-2", estimated_cost=1.0)
        self.assertTrue(r2["allow"])
        self.assertEqual(r2["pool"], "gemini")

        # Third reserve across shared pool must fail closed (2.0 already reserved vs 2.0 available)
        r3 = gate.reserve(assignee="gemini-neon", execution_id="exec-3", estimated_cost=1.0)
        self.assertFalse(r3["allow"])
        self.assertEqual(r3["code"], "QUOTA_EXHAUSTED")

    def test_gpt_requires_owner_binding_not_json_self_assertion(self):
        """B1: verified:true in observation JSON cannot self-certify GPT; only Owner account_bindings can."""
        self.assertNotIn("gpt", AGENTS)

        # Even if observation JSON claims account_evidence.verified=true, GPT MUST fail closed (QUOTA_UNKNOWN)
        _write_obs(self.obs_path, _fresh_obs(claude_pct=80.0, include_json_account_evidence=True))
        gate = self.make_gate()
        r_self_asserted = gate.preflight(assignee="gpt")
        self.assertFalse(r_self_asserted["allow"])
        self.assertEqual(r_self_asserted["code"], "QUOTA_UNKNOWN")
        self.assertEqual(r_self_asserted["pool"], "dot")

        # Non-owner cannot register account binding
        with self.assertRaises(PermissionError):
            gate.register_account_binding(
                assignee="gpt",
                pool="antigravity_claude_gpt",
                account_id="ag-acct-1",
                confirmed_by="deepseek",
            )

        # Only after Owner registers server-side account binding does GPT share antigravity_claude_gpt
        _write_obs(self.obs_path, _fresh_obs(claude_pct=2.0, include_json_account_evidence=False))
        gate.register_account_binding(
            assignee="gpt",
            pool="antigravity_claude_gpt",
            account_id="ag-acct-verified-1",
            confirmed_by="owner",
        )
        r_with_binding = gate.reserve(assignee="gpt", execution_id="gpt-exec-1", estimated_cost=1.0)
        self.assertTrue(r_with_binding["allow"])
        self.assertEqual(r_with_binding["pool"], "antigravity_claude_gpt")

        # Claude shares the same remaining pool (2.0 - 1.0 = 1.0 left)
        gate.register_approval(assignee="claude", approver="owner", scope="claude")
        r_claude = gate.reserve(assignee="claude", execution_id="claude-exec-1", estimated_cost=1.5)
        self.assertFalse(r_claude["allow"])
        self.assertEqual(r_claude["code"], "QUOTA_EXHAUSTED")

        # Budget view explicitly marks estimated reservation accounting & NOT_CONNECTED providers
        view = gate.budget_view()
        self.assertEqual(view["accounting_mode"], "estimated_reservation_units")
        self.assertEqual(view["provider_status"], "NOT_CONNECTED")

    def test_concurrent_reserves_never_overspend(self):
        _write_obs(self.obs_path, _fresh_obs(gemini_pct=5.0))
        gate = self.make_gate(config={"daily_cap": {"gemini": 5.0}, "member_daily_cap": 10.0})

        def attempt(i: int):
            return gate.reserve(assignee="gemini-neon", execution_id=f"conc-{i}", estimated_cost=1.0)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(attempt, range(12)))

        allowed = [r for r in results if r["allow"]]
        denied = [r for r in results if not r["allow"]]
        self.assertEqual(len(allowed), 5)
        self.assertEqual(len(denied), 7)
        view = gate.budget_view()
        self.assertAlmostEqual(view["pools"]["gemini"]["reserved"], 5.0)
        self.assertAlmostEqual(view["pools"]["gemini"]["remaining"], 0.0)

    def test_idempotent_reserve_commit_and_release(self):
        _write_obs(self.obs_path, _fresh_obs(deepseek_cny=10.0))
        gate = self.make_gate()

        r1 = gate.reserve(assignee="deepseek", execution_id="dup-1", estimated_cost=0.5)
        r2 = gate.reserve(assignee="deepseek", execution_id="dup-1", estimated_cost=0.5)
        self.assertTrue(r1["allow"] and r2["allow"])
        self.assertEqual(r1["reservation_id"], r2["reservation_id"])
        self.assertAlmostEqual(gate.budget_view()["pools"]["deepseek"]["reserved"], 0.5)

        c1 = gate.commit(r1["reservation_id"], actual_cost=0.4)
        c2 = gate.commit(r1["reservation_id"], actual_cost=0.4)
        self.assertTrue(c1["committed"] and c2["committed"])
        self.assertAlmostEqual(c2["actual_cost"], 0.4)
        self.assertAlmostEqual(gate.budget_view()["pools"]["deepseek"]["committed"], 0.4)
        self.assertAlmostEqual(gate.budget_view()["pools"]["deepseek"]["reserved"], 0.0)

        # Release idempotency
        r3 = gate.reserve(assignee="deepseek", execution_id="rel-1", estimated_cost=0.5)
        rel1 = gate.release(r3["reservation_id"], reason="failed")
        rel2 = gate.release(r3["reservation_id"], reason="failed")
        self.assertTrue(rel1["released"] and rel2["released"])
        self.assertAlmostEqual(gate.budget_view()["pools"]["deepseek"]["reserved"], 0.0)

    def test_claude_one_time_approval_and_codex_default_disabled(self):
        _write_obs(self.obs_path, _fresh_obs(claude_pct=80.0, codex_pct=80.0))
        gate = self.make_gate()

        # Codex disabled by default
        r_codex = gate.reserve(assignee="codex", execution_id="codex-1")
        self.assertFalse(r_codex["allow"])
        self.assertEqual(r_codex["code"], "TARGET_DISABLED")

        # Claude denied without approval
        r_c0 = gate.reserve(assignee="claude", execution_id="claude-0")
        self.assertFalse(r_c0["allow"])
        self.assertEqual(r_c0["code"], "APPROVAL_REQUIRED")

        # Non-owner cannot register approval
        with self.assertRaises(PermissionError):
            gate.register_approval(assignee="claude", approver="deepseek", scope="claude")

        # Owner registers one-time approval -> 1st succeeds, 2nd denied
        gate.register_approval(assignee="claude", approver="owner", scope="claude")
        r_c1 = gate.reserve(assignee="claude", execution_id="claude-1")
        self.assertTrue(r_c1["allow"])
        r_c2 = gate.reserve(assignee="claude", execution_id="claude-2")
        self.assertFalse(r_c2["allow"])
        self.assertEqual(r_c2["code"], "APPROVAL_REQUIRED")


class StoreAndHttpBudgetGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_store(self) -> Store:
        gate = BudgetGate(
            self.root / "budget.sqlite3",
            self.root / "quota_observations.json",
            collector_secret=TEST_COLLECTOR_SECRET,
        )
        store = Store(self.root / "meowteam.sqlite3", budget_gate=gate)
        self.addCleanup(store.close)
        return store

    def test_claim_denied_keeps_task_untouched_and_audits(self):
        store = self._make_store()
        created = store.create("leader", _task_input("gemini-neon"))
        task_id = created["task_id"]

        with self.assertRaises(Problem) as ctx:
            store.claim("gemini-neon", 90, runner="bridge")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.detail["code"], "QUOTA_UNKNOWN")

        after = store.get("leader", task_id)
        self.assertEqual(after["status"], "queued")
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(store.budget.list_active_reservations(), [])
        events = store.events("leader", 0, 50, task_id)["events"]
        self.assertIn("budget.denied", [e["type"] for e in events])

    def test_reserve_then_store_failure_releases_reservation(self):
        _write_obs(self.root / "quota_observations.json", _fresh_obs())
        store = self._make_store()
        created = store.create("leader", _task_input("gemini-neon"))
        task_id = created["task_id"]

        with patch.object(Store, "save", side_effect=RuntimeError("simulated sqlite failure")):
            with self.assertRaises(RuntimeError):
                store.claim("gemini-neon", 90, runner="bridge")

        # Reservation must have been released cleanly; task never became running
        self.assertEqual(store.budget.list_active_reservations(), [])
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["reserved"], 0.0)
        self.assertEqual(store.get("leader", task_id)["status"], "queued")

    def test_orphan_reservation_reconciliation(self):
        _write_obs(self.root / "quota_observations.json", _fresh_obs())
        store = self._make_store()

        # Create one real running task with valid reservation
        store.create("leader", _task_input("gemini-neon"))
        _task, _run_id = store.claim("gemini-neon", 90, runner="bridge")

        # Simulate crash window: orphan reservation in budget.sqlite3 with no running task
        orphan = store.budget.reserve(assignee="gemini-neon", execution_id="crashed-before-store-commit")
        self.assertTrue(orphan["allow"])
        self.assertEqual(len(store.budget.list_active_reservations()), 2)

        result = store.reconcile_orphan_reservations()
        self.assertEqual(result["committed"], [])
        self.assertEqual(result["released"], [orphan["reservation_id"]])
        self.assertEqual(len(store.budget.list_active_reservations()), 1)

    def test_reconcile_commits_completed_task_when_budget_commit_failed(self):
        _write_obs(self.root / "quota_observations.json", _fresh_obs())
        store = self._make_store()

        task_id = store.create("leader", _task_input("gemini-neon"))["task_id"]
        _, run_id = store.claim("gemini-neon", 90, runner="bridge")
        active = store.budget.list_active_reservations()
        self.assertEqual(len(active), 1)
        reservation_id = active[0]["reservation_id"]

        report = Report(
            kind="report",
            summary="Completed before budget commit crash",
            findings=[Finding(criterion="Verify gate behavior", result="unverified", detail="ok")],
        )
        # Simulate Store.complete succeeding in meowteam.sqlite3, then crashing on budget.commit
        with patch.object(BudgetGate, "commit", side_effect=RuntimeError("simulated budget commit failure")):
            with self.assertRaises(RuntimeError):
                store.complete(task_id, "gemini-neon", run_id, report)

        # Task is completed (review), reservation is still reserved (not committed yet)
        self.assertEqual(store.get("leader", task_id)["status"], "review")
        self.assertEqual(len(store.budget.list_active_reservations()), 1)
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["committed"], 0.0)

        # Reconciliation must COMMIT (not release!) the pending reservation
        reconciled = store.reconcile_orphan_reservations()
        self.assertEqual(reconciled["committed"], [reservation_id])
        self.assertEqual(reconciled["released"], [])
        self.assertEqual(store.budget.list_active_reservations(), [])
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["committed"], 1.0)
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["reserved"], 0.0)

        # Repeated reconciliation is idempotent and never double-charges
        reconciled_again = store.reconcile_orphan_reservations()
        self.assertEqual(reconciled_again, {"committed": [], "released": []})
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["committed"], 1.0)

    def test_complete_commits_and_fail_expire_release_by_reservation_id(self):
        _write_obs(self.root / "quota_observations.json", _fresh_obs())
        store = self._make_store()

        # Claim -> complete => committed
        t1 = store.create("leader", _task_input("gemini-neon"))["task_id"]
        _, run1 = store.claim("gemini-neon", 90, runner="bridge")
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["reserved"], 1.0)
        report = Report(
            kind="report",
            summary="Done",
            findings=[Finding(criterion="Verify gate behavior", result="unverified", detail="ok")],
        )
        store.complete(t1, "gemini-neon", run1, report)
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["reserved"], 0.0)
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["committed"], 1.0)

        # Claim -> expire => released
        store.create("leader", _task_input("gemini-neon"))
        store.claim("gemini-neon", 0, runner="bridge")
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["reserved"], 1.0)
        store.expire()
        self.assertAlmostEqual(store.budget.budget_view()["pools"]["gemini"]["reserved"], 0.0)

    def test_http_agent_claim_and_deepseek_reminder_only(self):
        with TestClient(
            build_app(self.root, Config(mode="bridge"), collector_secret=TEST_COLLECTOR_SECRET),
            base_url="http://127.0.0.1:8765",
        ) as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}

            # 1. Missing observation -> /api/v1/agent/claim returns 409 QUOTA_UNKNOWN
            r_create = client.post("/api/v1/tasks", headers=auth("leader"), json=_task_input("gemini-neon").model_dump())
            self.assertEqual(r_create.status_code, 201)
            r_claim = client.post("/api/v1/agent/claim", headers=auth("gemini-neon"))
            self.assertEqual(r_claim.status_code, 409)
            detail = r_claim.json()["detail"]
            self.assertEqual(detail["code"], "QUOTA_UNKNOWN")
            self.assertEqual(detail["pool"], "gemini")
            self.assertIn("reason", detail)

            # 2. DeepSeek can ONLY create recharge reminder; cannot register approvals
            r_ds_approve = client.post(
                "/api/v1/budget/approvals",
                headers=auth("deepseek"),
                json={"assignee": "claude", "scope": "claude"},
            )
            self.assertEqual(r_ds_approve.status_code, 403)

            r_ds_alert = client.post(
                "/api/v1/budget/alerts",
                headers=auth("deepseek"),
                json={"pool": "deepseek", "message": "Balance low, please top up"},
            )
            self.assertEqual(r_ds_alert.status_code, 201)
            self.assertEqual(r_ds_alert.json()["code"], "RECHARGE_REMINDER")

            # Reminder did NOT unblock claim
            self.assertEqual(client.post("/api/v1/agent/claim", headers=auth("gemini-neon")).status_code, 409)

            # 3. Write fresh observations -> Codex still 403 TARGET_DISABLED; Claude 403 APPROVAL_REQUIRED
            _write_obs(self.root / "quota_observations.json", _fresh_obs())
            client.post("/api/v1/tasks", headers=auth("leader"), json=_task_input("codex").model_dump())
            r_codex = client.post("/api/v1/agent/claim", headers=auth("codex"))
            self.assertEqual(r_codex.status_code, 403)
            self.assertEqual(r_codex.json()["detail"]["code"], "TARGET_DISABLED")
            self.assertEqual(r_codex.json()["detail"]["pool"], "work_codex")

            c_task = client.post(
                "/api/v1/tasks",
                headers=auth("leader"),
                json=_task_input("claude", complex_engineering=True).model_dump(),
            ).json()["task_id"]
            client.post(
                f"/api/v1/tasks/{c_task}/verdict/execution",
                headers=auth("owner"),
                json={"approve": True, "reason": "Allow queue entry"},
            )
            r_claude_denied = client.post("/api/v1/agent/claim", headers=auth("claude"))
            self.assertEqual(r_claude_denied.status_code, 403)
            self.assertEqual(r_claude_denied.json()["detail"]["code"], "APPROVAL_REQUIRED")

            # Owner grants one-time budget approval -> Claude claim succeeds
            r_own_approve = client.post(
                "/api/v1/budget/approvals",
                headers=auth("owner"),
                json={"assignee": "claude", "scope": "claude"},
            )
            self.assertEqual(r_own_approve.status_code, 201)
            r_claude_ok = client.post("/api/v1/agent/claim", headers=auth("claude"))
            self.assertEqual(r_claude_ok.status_code, 200)

            # GPT preflight without Owner account_binding -> QUOTA_UNKNOWN (does not write binding)
            r_gpt = client.post(
                "/api/v1/budget/preflight",
                headers=auth("leader"),
                json={"assignee": "gpt"},
            )
            self.assertEqual(r_gpt.status_code, 200)
            self.assertFalse(r_gpt.json()["allow"])
            self.assertEqual(r_gpt.json()["code"], "QUOTA_UNKNOWN")

            # account-bindings endpoint is strictly owner-only (leader/deepseek/gemini-neon all 403)
            binding_body = {
                "assignee": "gpt",
                "pool": "antigravity_claude_gpt",
                "account_id": "ag-owner-verified-1",
            }
            for non_owner in ("leader", "deepseek", "gemini-neon"):
                r_forbid = client.post(
                    "/api/v1/budget/account-bindings",
                    headers=auth(non_owner),
                    json=binding_body,
                )
                self.assertEqual(r_forbid.status_code, 403, f"{non_owner} must not write account_bindings")

            # Owner confirms binding -> 201, then GPT preflight resolves to antigravity_claude_gpt
            r_bind_ok = client.post(
                "/api/v1/budget/account-bindings",
                headers=auth("owner"),
                json=binding_body,
            )
            self.assertEqual(r_bind_ok.status_code, 201)
            r_gpt_ok = client.post(
                "/api/v1/budget/preflight",
                headers=auth("leader"),
                json={"assignee": "gpt"},
            )
            self.assertEqual(r_gpt_ok.status_code, 200)
            self.assertTrue(r_gpt_ok.json()["allow"])
            self.assertEqual(r_gpt_ok.json()["pool"], "antigravity_claude_gpt")

    def test_hydrogen_paused_by_default_while_neon_claims_normally(self):
        """B2: server-side assignee policy blocks gemini-hydrogen even if preflight passes target_enabled=True."""
        _write_obs(self.root / "quota_observations.json", _fresh_obs(gemini_pct=80.0))
        with TestClient(
            build_app(self.root, Config(mode="bridge"), collector_secret=TEST_COLLECTOR_SECRET),
            base_url="http://127.0.0.1:8765",
        ) as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}

            # Preflight with target_enabled=True MUST still deny gemini-hydrogen
            r_pre = client.post(
                "/api/v1/budget/preflight",
                headers=auth("leader"),
                json={"assignee": "gemini-hydrogen", "target_enabled": True},
            )
            self.assertEqual(r_pre.status_code, 200)
            self.assertFalse(r_pre.json()["allow"])
            self.assertEqual(r_pre.json()["code"], "TARGET_DISABLED")

            # Hydrogen claim rejected with 403 TARGET_DISABLED; task stays queued
            h_task = client.post(
                "/api/v1/tasks", headers=auth("leader"), json=_task_input("gemini-hydrogen").model_dump()
            ).json()["task_id"]
            r_h_claim = client.post("/api/v1/agent/claim", headers=auth("gemini-hydrogen"))
            self.assertEqual(r_h_claim.status_code, 403)
            self.assertEqual(r_h_claim.json()["detail"]["code"], "TARGET_DISABLED")
            self.assertEqual(client.get(f"/api/v1/tasks/{h_task}", headers=auth("leader")).json()["status"], "queued")

            # Neon on the same gemini pool claims normally
            client.post("/api/v1/tasks", headers=auth("leader"), json=_task_input("gemini-neon").model_dump())
            r_n_claim = client.post("/api/v1/agent/claim", headers=auth("gemini-neon"))
            self.assertEqual(r_n_claim.status_code, 200)
            self.assertEqual(r_n_claim.json()["task"]["status"], "running")


class StartupCollectorSecretTests(unittest.TestCase):
    """P0: MEOWTEAM_COLLECTOR_SECRET startup injection & fail-closed validation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / "bridge.json"
        self.cfg_path.write_text(json.dumps({"mode": "bridge"}), encoding="utf-8")

    def test_load_collector_secret_missing_invalid_and_valid(self):
        self.assertEqual(load_collector_secret({}), (None, "missing"))
        for bad in ("", "   ", "short-15-bytes!", "  padded-secret-16bytes ", "密钥密钥密钥密钥密钥密钥密钥密钥"):
            self.assertEqual(
                load_collector_secret({COLLECTOR_SECRET_ENV: bad}),
                (None, "invalid"),
                f"expected invalid for {bad!r}",
            )
        valid = "collector-secret-16bytes-ok"
        self.assertEqual(
            load_collector_secret({COLLECTOR_SECRET_ENV: valid}),
            (valid.encode("ascii"), "configured"),
        )

    def _run_cli_and_capture_app(self, env_override: dict[str, str]):
        captured = {}
        real_build_app = build_app

        def spy_build_app(data_dir, config, *, port=8765, budget_config=None, collector_secret=None):
            captured["collector_secret"] = collector_secret
            app = real_build_app(
                data_dir, config, port=port, budget_config=budget_config, collector_secret=collector_secret,
            )
            captured["app"] = app
            return app

        def fake_uvicorn_run(app, **kwargs):
            captured["uvicorn_app"] = app

        buf = io.StringIO()
        clean_env = {k: v for k, v in os.environ.items() if k != COLLECTOR_SECRET_ENV}
        clean_env.update(env_override)
        with patch.dict(os.environ, clean_env, clear=True):
            with patch("meowteam.__main__.build_app", side_effect=spy_build_app):
                with patch("meowteam.__main__.uvicorn.run", side_effect=fake_uvicorn_run):
                    with redirect_stdout(buf):
                        cli_main(["--config", str(self.cfg_path), "--data-dir", str(self.root)])
        return captured, buf.getvalue()

    def test_cli_missing_invalid_and_valid_secret_end_to_end(self):
        secret_str = "super-secret-collector-key-01"
        secret_bytes = secret_str.encode("ascii")
        _write_obs(self.root / "quota_observations.json", _fresh_obs(), signed=True, secret=secret_bytes)

        # 1. Missing env -> build_app receives None, claim fails closed (409 QUOTA_UNVERIFIED)
        cap_missing, out_missing = self._run_cli_and_capture_app({})
        self.assertIsNone(cap_missing["collector_secret"])
        self.assertIn("missing (fail-closed)", out_missing)
        with TestClient(cap_missing["app"], base_url="http://127.0.0.1:8765") as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}
            client.post("/api/v1/tasks", headers=auth("leader"), json=_task_input("gemini-neon").model_dump())
            r_deny = client.post("/api/v1/agent/claim", headers=auth("gemini-neon"))
            self.assertEqual(r_deny.status_code, 409)
            self.assertEqual(r_deny.json()["detail"]["code"], "QUOTA_UNVERIFIED")

        # 2. Invalid env (too short) -> build_app receives None, claim still fails closed
        cap_invalid, out_invalid = self._run_cli_and_capture_app({COLLECTOR_SECRET_ENV: "too-short"})
        self.assertIsNone(cap_invalid["collector_secret"])
        self.assertIn("invalid (fail-closed)", out_invalid)
        self.assertNotIn("too-short", out_invalid)
        with TestClient(cap_invalid["app"], base_url="http://127.0.0.1:8765") as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}
            r_deny2 = client.post("/api/v1/agent/claim", headers=auth("gemini-neon"))
            self.assertEqual(r_deny2.status_code, 409)
            self.assertEqual(r_deny2.json()["detail"]["code"], "QUOTA_UNVERIFIED")

        # 3. Valid env -> build_app receives exact bytes, secret never logged, signed observation passes
        cap_valid, out_valid = self._run_cli_and_capture_app({COLLECTOR_SECRET_ENV: secret_str})
        self.assertEqual(cap_valid["collector_secret"], secret_bytes)
        self.assertIn("configured", out_valid)
        self.assertNotIn(secret_str, out_valid)
        with TestClient(cap_valid["app"], base_url="http://127.0.0.1:8765") as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}
            r_ok = client.post("/api/v1/agent/claim", headers=auth("gemini-neon"))
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["task"]["status"], "running")


if __name__ == "__main__":
    unittest.main()
