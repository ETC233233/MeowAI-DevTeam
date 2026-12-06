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
from decimal import Decimal
from pathlib import Path
import sqlite3
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.__main__ import (
    COLLECTOR_SECRET_ENV,
    DEEPSEEK_CURRENCY_ENV,
    load_collector_secret,
    load_deepseek_currency,
    main as cli_main,
)
from meowteam.budget import BudgetGate
from meowteam.protocol import AGENTS, Config, Report, Finding, TaskInput
from meowteam.quota_center import MAX_OBSERVATIONS_BYTES, write_signed_observations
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
            "currency": "CNY",
            "balance_cny": str(deepseek_cny),
            "today_cny": "0",
            "account_binding": {"api_account_id": "ds-test-acct"},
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
        self.assertEqual(Decimal(view["pools"]["gemini"]["reserved"]), Decimal("5"))
        self.assertEqual(Decimal(view["pools"]["gemini"]["remaining"]), Decimal("0"))

    def test_idempotent_reserve_commit_and_release(self):
        _write_obs(self.obs_path, _fresh_obs(deepseek_cny=10.0))
        gate = self.make_gate()
        gate.register_account_binding(
            assignee="deepseek", pool="deepseek", account_id="ds-test-acct", confirmed_by="owner",
        )

        r1 = gate.reserve(assignee="deepseek", execution_id="dup-1", estimated_cost=Decimal("0.5"))
        r2 = gate.reserve(assignee="deepseek", execution_id="dup-1", estimated_cost=Decimal("0.5"))
        self.assertTrue(r1["allow"] and r2["allow"])
        self.assertEqual(r1["reservation_id"], r2["reservation_id"])
        self.assertEqual(Decimal(gate.budget_view()["pools"]["deepseek"]["reserved"]), Decimal("0.5"))

        c1 = gate.commit(r1["reservation_id"], actual_cost=Decimal("0.4"))
        c2 = gate.commit(r1["reservation_id"], actual_cost=Decimal("0.4"))
        self.assertTrue(c1["committed"] and c2["committed"])
        self.assertEqual(Decimal(c2["actual_cost"]), Decimal("0.4"))
        self.assertEqual(Decimal(gate.budget_view()["pools"]["deepseek"]["committed"]), Decimal("0.4"))
        self.assertEqual(Decimal(gate.budget_view()["pools"]["deepseek"]["reserved"]), Decimal("0"))

        # Release idempotency
        r3 = gate.reserve(assignee="deepseek", execution_id="rel-1", estimated_cost=Decimal("0.5"))
        rel1 = gate.release(r3["reservation_id"], reason="failed")
        rel2 = gate.release(r3["reservation_id"], reason="failed")
        self.assertTrue(rel1["released"] and rel2["released"])
        self.assertEqual(Decimal(gate.budget_view()["pools"]["deepseek"]["reserved"]), Decimal("0"))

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
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["reserved"]), Decimal("0"))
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
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["committed"]), Decimal("0"))

        # Reconciliation must COMMIT (not release!) the pending reservation
        reconciled = store.reconcile_orphan_reservations()
        self.assertEqual(reconciled["committed"], [reservation_id])
        self.assertEqual(reconciled["released"], [])
        self.assertEqual(store.budget.list_active_reservations(), [])
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["committed"]), Decimal("1"))
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["reserved"]), Decimal("0"))

        # Repeated reconciliation is idempotent and never double-charges
        reconciled_again = store.reconcile_orphan_reservations()
        self.assertEqual(reconciled_again, {"committed": [], "released": []})
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["committed"]), Decimal("1"))

    def test_complete_commits_and_fail_expire_release_by_reservation_id(self):
        _write_obs(self.root / "quota_observations.json", _fresh_obs())
        store = self._make_store()

        # Claim -> complete => committed
        t1 = store.create("leader", _task_input("gemini-neon"))["task_id"]
        _, run1 = store.claim("gemini-neon", 90, runner="bridge")
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["reserved"]), Decimal("1"))
        report = Report(
            kind="report",
            summary="Done",
            findings=[Finding(criterion="Verify gate behavior", result="unverified", detail="ok")],
        )
        store.complete(t1, "gemini-neon", run1, report)
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["reserved"]), Decimal("0"))
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["committed"]), Decimal("1"))

        # Claim -> expire => released
        store.create("leader", _task_input("gemini-neon"))
        store.claim("gemini-neon", 0, runner="bridge")
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["reserved"]), Decimal("1"))
        store.expire()
        self.assertEqual(Decimal(store.budget.budget_view()["pools"]["gemini"]["reserved"]), Decimal("0"))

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


class BudgetGateF1ToF7Tests(unittest.TestCase):
    """Comprehensive tests for PR #13 F1, F2, F5, F6, F7 fixes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obs_path = self.root / "quota_observations.json"
        self.db_path = self.root / "budget.sqlite3"

    def _make_gate(self, config: dict | None = None, *, bind_deepseek: bool = True) -> BudgetGate:
        gate = BudgetGate(
            self.db_path, self.obs_path, config=config, collector_secret=TEST_COLLECTOR_SECRET,
        )
        self.addCleanup(gate.close)
        if bind_deepseek:
            gate.register_account_binding(
                assignee="deepseek", pool="deepseek", account_id="ds-test-acct", confirmed_by="owner",
            )
        return gate

    def test_f1_decimal_end_to_end_precision_exhaustion_large_and_ledger(self):
        # 1. 0.1 + 0.2 == 0.3, exact exhaustion, and minimal-precision overshoot
        _write_obs(self.obs_path, _fresh_obs(deepseek_cny="0.30"))
        gate = self._make_gate()
        r1 = gate.reserve(assignee="deepseek", execution_id="e1", estimated_cost=Decimal("0.1"))
        r2 = gate.reserve(assignee="deepseek", execution_id="e2", estimated_cost="0.2")
        self.assertTrue(r1["allow"] and r2["allow"])
        self.assertEqual(Decimal(gate.budget_view()["pools"]["deepseek"]["reserved"]), Decimal("0.3"))

        # Exceeding balance by minimal precision (0.0001) fails closed
        r3 = gate.reserve(assignee="deepseek", execution_id="e3", estimated_cost=Decimal("0.0001"))
        self.assertFalse(r3["allow"])
        self.assertEqual(r3["code"], "QUOTA_EXHAUSTED")

        # Commit & release ledger exactness
        c1 = gate.commit(r1["reservation_id"], actual_cost=Decimal("0.05"))
        self.assertTrue(c1["committed"])
        self.assertEqual(c1["actual_cost"], "0.05")
        rel2 = gate.release(r2["reservation_id"], reason="cancelled")
        self.assertTrue(rel2["released"])
        view = gate.budget_view()["pools"]["deepseek"]
        self.assertEqual(Decimal(view["committed"]), Decimal("0.05"))
        self.assertEqual(Decimal(view["reserved"]), Decimal("0"))
        self.assertEqual(Decimal(view["remaining"]), Decimal("9.95"))

        # 2. Large amount exceeding IEEE-754 float64 53-bit precision (123456789012345.01)
        large_balance = "123456789012345.01"
        _write_obs(self.obs_path, _fresh_obs(deepseek_cny=large_balance))
        large_gate = BudgetGate(
            self.root / "large.sqlite3",
            self.obs_path,
            config={
                "daily_cap": {"deepseek": "200000000000000.00"},
                "member_daily_cap": "200000000000000.00",
                "task_cap": "200000000000000.00",
            },
            collector_secret=TEST_COLLECTOR_SECRET,
        )
        self.addCleanup(large_gate.close)
        large_gate.register_account_binding(
            assignee="deepseek", pool="deepseek", account_id="ds-test-acct", confirmed_by="owner",
        )
        rl1 = large_gate.reserve(assignee="deepseek", execution_id="big-1", estimated_cost=Decimal("123456789012345.00"))
        self.assertTrue(rl1["allow"])
        self.assertEqual(rl1["estimated_cost"], "123456789012345")
        # Exact remaining is 0.01: 0.01 succeeds, 0.01 more fails
        rl2 = large_gate.reserve(assignee="deepseek", execution_id="big-2", estimated_cost=Decimal("0.01"))
        self.assertTrue(rl2["allow"])
        rl3 = large_gate.reserve(assignee="deepseek", execution_id="big-3", estimated_cost=Decimal("0.01"))
        self.assertFalse(rl3["allow"])
        self.assertEqual(rl3["code"], "QUOTA_EXHAUSTED")
        self.assertEqual(large_gate.budget_view()["pools"]["deepseek"]["reserved"], large_balance)

    def test_f1_legacy_real_sqlite_schema_migration_preserves_rows(self):
        legacy_db = self.root / "legacy_budget.sqlite3"
        now_ts = datetime.now(timezone.utc).timestamp()
        conn = sqlite3.connect(legacy_db)
        try:
            conn.executescript(
                """
                CREATE TABLE reservations (
                    reservation_id TEXT PRIMARY KEY,
                    assignee TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    pool TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    estimated REAL NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('reserved', 'committed', 'released')),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(assignee, execution_id)
                );
                CREATE TABLE ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reservation_id TEXT,
                    assignee TEXT NOT NULL,
                    pool TEXT NOT NULL,
                    units REAL NOT NULL,
                    kind TEXT NOT NULL,
                    at REAL NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO reservations VALUES('res-old-1','deepseek','','deepseek','exec-old-1',0.05,'reserved',?,?)",
                (now_ts, now_ts),
            )
            conn.execute(
                "INSERT INTO ledger(reservation_id, assignee, pool, units, kind, at)"
                " VALUES('res-old-0','deepseek','deepseek',0.25,'commit',?)",
                (now_ts,),
            )
            conn.commit()
        finally:
            conn.close()

        # Opening BudgetGate automatically migrates REAL -> TEXT and preserves exact rows
        gate = BudgetGate(legacy_db, self.obs_path, collector_secret=TEST_COLLECTOR_SECRET)
        self.addCleanup(gate.close)
        res_cols = {
            r["name"]: r["type"].upper()
            for r in gate._conn.execute("PRAGMA table_info(reservations)").fetchall()
        }
        led_cols = {
            r["name"]: r["type"].upper()
            for r in gate._conn.execute("PRAGMA table_info(ledger)").fetchall()
        }
        self.assertEqual(res_cols["estimated"], "TEXT")
        self.assertEqual(led_cols["units"], "TEXT")
        view = gate.budget_view()["pools"]["deepseek"]
        self.assertEqual(Decimal(view["reserved"]), Decimal("0.05"))
        self.assertEqual(Decimal(view["committed"]), Decimal("0.25"))

    def test_f2_http_revoke_account_binding_is_owner_only_and_denies_deepseek(self):
        _write_obs(self.root / "quota_observations.json", _fresh_obs(deepseek_cny="20.00"))
        with TestClient(
            build_app(self.root, Config(mode="bridge"), collector_secret=TEST_COLLECTOR_SECRET),
            base_url="http://127.0.0.1:8765",
        ) as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}

            # Without owner binding -> QUOTA_UNVERIFIED
            r0 = client.post("/api/v1/budget/preflight", headers=auth("leader"), json={"assignee": "deepseek"})
            self.assertFalse(r0.json()["allow"])
            self.assertEqual(r0.json()["code"], "QUOTA_UNVERIFIED")

            # Owner binds -> allowed
            r_bind = client.post(
                "/api/v1/budget/account-bindings",
                headers=auth("owner"),
                json={"assignee": "deepseek", "pool": "deepseek", "account_id": "ds-test-acct"},
            )
            self.assertEqual(r_bind.status_code, 201)
            r1 = client.post("/api/v1/budget/preflight", headers=auth("leader"), json={"assignee": "deepseek"})
            self.assertTrue(r1.json()["allow"])

            # Non-owner cannot revoke
            for role in ("leader", "deepseek", "gemini-neon"):
                r_forbid = client.post(
                    "/api/v1/budget/account-bindings/revoke",
                    headers=auth(role),
                    json={"assignee": "deepseek"},
                )
                self.assertEqual(r_forbid.status_code, 403)

            # Owner revokes -> immediately denied
            r_rev = client.post(
                "/api/v1/budget/account-bindings/revoke",
                headers=auth("owner"),
                json={"assignee": "deepseek"},
            )
            self.assertEqual(r_rev.status_code, 200)
            self.assertTrue(r_rev.json()["revoked"])
            r2 = client.post("/api/v1/budget/preflight", headers=auth("leader"), json={"assignee": "deepseek"})
            self.assertFalse(r2.json()["allow"])
            self.assertEqual(r2.json()["code"], "QUOTA_UNVERIFIED")

    def test_f5_oversized_and_large_valid_and_corrupt_observation_files(self):
        gate = self._make_gate()

        # 1. File > 65536 bytes but < 1 MiB reads cleanly (old 64 KiB cap would have broken this)
        payload = _fresh_obs(deepseek_cny="10.00")
        payload["gemini"]["note"] = "x" * 70_000
        _write_obs(self.obs_path, payload)
        self.assertGreater(self.obs_path.stat().st_size, 65_536)
        self.assertLess(self.obs_path.stat().st_size, MAX_OBSERVATIONS_BYTES)
        self.assertTrue(gate.preflight(assignee="deepseek")["allow"])

        # 2. File > MAX_OBSERVATIONS_BYTES (1 MiB) fails closed with CONFIG_INVALID without wiping
        oversized_bytes = b"{" + (b" " * (MAX_OBSERVATIONS_BYTES + 128)) + b"}"
        self.obs_path.write_bytes(oversized_bytes)
        r_big = gate.preflight(assignee="deepseek")
        self.assertFalse(r_big["allow"])
        self.assertEqual(r_big["code"], "CONFIG_INVALID")
        self.assertEqual(r_big["observation"]["status"], "oversized")
        self.assertEqual(self.obs_path.stat().st_size, len(oversized_bytes))

        # 3. Corrupt JSON fails closed with CONFIG_INVALID and preserves original bytes
        corrupt_bytes = b'{"deepseek": {"broken": '
        self.obs_path.write_bytes(corrupt_bytes)
        r_corrupt = gate.preflight(assignee="deepseek")
        self.assertFalse(r_corrupt["allow"])
        self.assertEqual(r_corrupt["code"], "CONFIG_INVALID")
        self.assertEqual(r_corrupt["observation"]["status"], "corrupt")
        self.assertEqual(self.obs_path.read_bytes(), corrupt_bytes)

    def test_f6_deepseek_currency_config_and_env_validation(self):
        self.assertEqual(load_deepseek_currency({}), (None, "default"))
        self.assertEqual(load_deepseek_currency({DEEPSEEK_CURRENCY_ENV: "usd"}), ("USD", "configured"))
        self.assertEqual(load_deepseek_currency({DEEPSEEK_CURRENCY_ENV: "CNY"}), ("CNY", "configured"))
        for bad in ("", "EUR", "JPY", "   "):
            self.assertEqual(load_deepseek_currency({DEEPSEEK_CURRENCY_ENV: bad}), (None, "invalid"))

        # Invalid currency in BudgetGate config -> CONFIG_INVALID
        _write_obs(self.obs_path, _fresh_obs(deepseek_cny="10.00"))
        gate_bad = self._make_gate(config={"deepseek_currency": "EUR"})
        r_bad = gate_bad.preflight(assignee="deepseek")
        self.assertFalse(r_bad["allow"])
        self.assertEqual(r_bad["code"], "CONFIG_INVALID")

        # Invalid env at CLI startup -> SystemExit(2) / non-zero exit (fail closed)
        cfg_path = self.root / "bridge.json"
        cfg_path.write_text(json.dumps({"mode": "bridge"}), encoding="utf-8")
        with patch.dict(os.environ, {DEEPSEEK_CURRENCY_ENV: "EUR"}, clear=False):
            with self.assertRaises(SystemExit):
                cli_main(["--config", str(cfg_path), "--data-dir", str(self.root)])

        # Config(deepseek_currency="USD") wired into build_app -> BudgetGate
        with TestClient(
            build_app(self.root, Config(mode="bridge", deepseek_currency="USD"), collector_secret=TEST_COLLECTOR_SECRET),
            base_url="http://127.0.0.1:8765",
        ) as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}
            view = client.get("/api/v1/budget", headers=auth("leader")).json()
            self.assertEqual(view["pools"]["deepseek"]["unit"], "usd")

    def test_f7_invalid_numbers_never_raise_unhandled_exceptions(self):
        _write_obs(self.obs_path, _fresh_obs(deepseek_cny="10.00"))
        gate = self._make_gate()

        bad_inputs = (
            float("nan"),
            float("inf"),
            float("-inf"),
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            -1,
            -0.01,
            True,
            False,
            "not-a-number",
            "",
            "NaN",
            "Infinity",
        )
        for bad in bad_inputs:
            r_pre = gate.preflight(assignee="deepseek", estimated_cost=bad)
            self.assertFalse(r_pre["allow"], f"preflight must reject {bad!r}")
            self.assertEqual(r_pre["code"], "CONFIG_INVALID", f"preflight code for {bad!r}")

            r_res = gate.reserve(assignee="deepseek", execution_id=f"bad-{type(bad).__name__}-{bad}", estimated_cost=bad)
            self.assertFalse(r_res["allow"], f"reserve must reject {bad!r}")
            self.assertEqual(r_res["code"], "CONFIG_INVALID")

        # Invalid actual_cost on commit -> CONFIG_INVALID
        ok_res = gate.reserve(assignee="deepseek", execution_id="ok-commit-bad", estimated_cost=Decimal("0.05"))
        self.assertTrue(ok_res["allow"])
        for bad in (float("nan"), float("inf"), Decimal("NaN"), -1, True, "abc"):
            c_bad = gate.commit(ok_res["reservation_id"], actual_cost=bad)
            self.assertFalse(c_bad["committed"])
            self.assertEqual(c_bad["code"], "CONFIG_INVALID")

        # HTTP POST /api/v1/budget/preflight with string NaN/Infinity/negative returns 200 CONFIG_INVALID (never 500)
        with TestClient(
            build_app(self.root, Config(mode="bridge"), collector_secret=TEST_COLLECTOR_SECRET),
            base_url="http://127.0.0.1:8765",
        ) as client:
            tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
            auth = lambda r: {"Authorization": "Bearer " + tokens[r]}
            for bad_json in ("NaN", "Infinity", "-1", "abc"):
                resp = client.post(
                    "/api/v1/budget/preflight",
                    headers=auth("leader"),
                    json={"assignee": "deepseek", "estimated_cost": bad_json},
                )
                self.assertEqual(resp.status_code, 200, f"HTTP preflight must not 500 on {bad_json!r}")
                self.assertFalse(resp.json()["allow"])
                self.assertEqual(resp.json()["code"], "CONFIG_INVALID")


if __name__ == "__main__":
    unittest.main()
