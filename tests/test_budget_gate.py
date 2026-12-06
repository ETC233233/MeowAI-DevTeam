"""Automated tests for Issue #11 server-side Budget Gate (isolated temporary SQLite only)."""
from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.budget import BudgetGate
from meowteam.protocol import AGENTS, Config, Report, Finding, TaskInput
from meowteam.server import build_app
from meowteam.store import Problem, Store


def _write_obs(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _fresh_obs(*, now: datetime | None = None, gemini_pct: float = 80.0,
               claude_pct: float = 80.0, deepseek_cny: float = 50.0,
               codex_pct: float = 80.0, gpt_shared: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    iso = now.isoformat()
    antigravity_row = {
        "checked_at": iso,
        "source": "antigravity:usage-snapshot",
        "five_hour_pct": claude_pct,
        "weekly_pct": claude_pct,
    }
    if gpt_shared:
        antigravity_row["account_evidence"] = {
            "verified": True,
            "account_id": "ag-acct-verified-1",
            "members": ["claude", "gpt"],
        }
    return {
        "gemini": {
            "checked_at": iso,
            "source": "antigravity:usage-snapshot",
            "five_hour_pct": gemini_pct,
            "weekly_pct": gemini_pct,
        },
        "antigravity_claude_gpt": antigravity_row,
        "deepseek": {
            "checked_at": iso,
            "source": "deepseek-harness:wallet",
            "balance_cny": deepseek_cny,
            "today_cny": 0.0,
        },
        "work_codex": {
            "checked_at": iso,
            "source": "openai:account-usage",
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

    def make_gate(self, config: dict | None = None) -> BudgetGate:
        gate = BudgetGate(self.db_path, self.obs_path, config=config)
        self.addCleanup(gate.close)
        return gate

    def test_fail_closed_unknown_unverified_stale_and_exhausted(self):
        gate = self.make_gate()

        # 1. Missing observations file -> QUOTA_UNKNOWN
        r_missing = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_missing["allow"])
        self.assertEqual(r_missing["code"], "QUOTA_UNKNOWN")

        # 2. Unverified / forbidden source -> QUOTA_UNVERIFIED
        now = datetime.now(timezone.utc)
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": now.isoformat(),
                "source": "self_reported",
                "five_hour_pct": 90,
                "weekly_pct": 90,
            }
        })
        r_unverified = gate.preflight(assignee="gemini-neon")
        self.assertFalse(r_unverified["allow"])
        self.assertEqual(r_unverified["code"], "QUOTA_UNVERIFIED")

        # 3. Stale (>900s) -> QUOTA_STALE
        stale_ts = (now - timedelta(seconds=1200)).isoformat()
        _write_obs(self.obs_path, {
            "gemini": {
                "checked_at": stale_ts,
                "source": "antigravity:usage-snapshot",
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
                "checked_at": now.isoformat(),
                "expires_at": (now - timedelta(seconds=5)).isoformat(),
                "source": "antigravity:usage-snapshot",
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

    def test_shared_gemini_pool_accounting(self):
        _write_obs(self.obs_path, _fresh_obs(gemini_pct=2.0))
        gate = self.make_gate()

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

    def test_gpt_requires_account_evidence_and_not_in_protocol_agents(self):
        self.assertNotIn("gpt", AGENTS)

        # Without account evidence -> GPT fails closed with QUOTA_UNKNOWN on dot pool
        _write_obs(self.obs_path, _fresh_obs(claude_pct=80.0, gpt_shared=False))
        gate = self.make_gate()
        r_no_evidence = gate.preflight(assignee="gpt")
        self.assertFalse(r_no_evidence["allow"])
        self.assertEqual(r_no_evidence["code"], "QUOTA_UNKNOWN")
        self.assertEqual(r_no_evidence["pool"], "dot")

        # With verified account_evidence -> GPT shares antigravity_claude_gpt pool
        _write_obs(self.obs_path, _fresh_obs(claude_pct=2.0, gpt_shared=True))
        r_with_evidence = gate.reserve(assignee="gpt", execution_id="gpt-exec-1", estimated_cost=1.0)
        self.assertTrue(r_with_evidence["allow"])
        self.assertEqual(r_with_evidence["pool"], "antigravity_claude_gpt")

        # Claude shares the same remaining pool (2.0 - 1.0 = 1.0 left)
        gate.register_approval(assignee="claude", approver="owner", scope="claude")
        r_claude = gate.reserve(assignee="claude", execution_id="claude-exec-1", estimated_cost=1.5)
        self.assertFalse(r_claude["allow"])
        self.assertEqual(r_claude["code"], "QUOTA_EXHAUSTED")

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

    def test_claim_denied_keeps_task_untouched_and_audits(self):
        store = Store(self.root / "meowteam.sqlite3")
        self.addCleanup(store.close)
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
        store = Store(self.root / "meowteam.sqlite3")
        self.addCleanup(store.close)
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
        store = Store(self.root / "meowteam.sqlite3")
        self.addCleanup(store.close)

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
        store = Store(self.root / "meowteam.sqlite3")
        self.addCleanup(store.close)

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
        store = Store(self.root / "meowteam.sqlite3")
        self.addCleanup(store.close)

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
        with TestClient(build_app(self.root, Config(mode="bridge")), base_url="http://127.0.0.1:8765") as client:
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

            # GPT preflight without account evidence -> QUOTA_UNKNOWN
            r_gpt = client.post(
                "/api/v1/budget/preflight",
                headers=auth("leader"),
                json={"assignee": "gpt"},
            )
            self.assertEqual(r_gpt.status_code, 200)
            self.assertFalse(r_gpt.json()["allow"])
            self.assertEqual(r_gpt.json()["code"], "QUOTA_UNKNOWN")


if __name__ == "__main__":
    unittest.main()
