"""Offline tests for MeowAI 1.1 P1:
- DeepSeek-V4.1-Flash-1214 first-class profile, aliases, QA eligibility, CUA default-off
- AC-05: Quota pacing (use_it_or_lose_it, throttling, <10% low_skip) & smart team planning
- AC-06: Cross-pool reviewer preference & whole-task combined budget projection
- AC-07: Model role tier & max_effort_ceiling persistence, enforcement, stage effort policy, rework clamp
- DeepSeek Headless full auto-pipeline: zero-slot-leak pre-check, Codex <-> DeepSeek cross-vendor
  unattended verification, auto-QA, auto-rework, and attested Harness identity gate.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from meowteam.budget import BudgetGate
from meowteam.direct_quota import client_ref
from meowteam.quota_center import sign_observation
from meowteam.subscriptions import pool_pacing, subscription_advice
from meowteam.unified import build_hub
from starlette.testclient import TestClient
from meowteam.v1.codex_adapter import CodexCliAdapter, CodexWakeStore
from meowteam.v1.deepseek_adapter import DeepSeekHarnessAdapter, DeepSeekWakeStore
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.hub_routes import build_scheduler_dispatchers
from meowteam.v1.orchestrator import V1Orchestrator
from meowteam.v1.profiles import load_model_profiles, resolve_stage_effort
from meowteam.v1.quota_collector import collect_and_write_deepseek_observation
from meowteam.v1.scheduler import PipelineScheduler, escalate_effort
from meowteam.v1.team_plan import PlanInput, evidence, plan


COLLECTOR_SECRET = b"p1-offline-collector-secret-32b!"


def _run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "p1-test@example.invalid")
    _run_git(repo, "config", "user.name", "P1 Test")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "check_app.py").write_text(
        "import app\nassert app.VALUE == 2, f'expected 2 got {app.VALUE}'\nprint('OK')\n",
        encoding="utf-8",
    )
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "initial")
    head = _run_git(repo, "rev-parse", "HEAD")
    return repo, head


class P1ProfileAndPacingTests(unittest.TestCase):
    def test_deepseek_1214_profile_aliases_qa_and_cua_default_off(self) -> None:
        reg = load_model_profiles(
            enable_deepseek_dispatch=True,
            enable_codex_dispatch=True,
            enable_flagship_models=True,
        )
        for alias in (
            "deepseek",
            "deepseek-flash",
            "deepseek-v4.1-flash-1017",
            "deepseek-v4.1-flash-1214",
            "deepseek-1214",
        ):
            prof = reg.get(alias)
            self.assertIsNotNone(prof, f"alias {alias} should resolve")
            assert prof is not None
            self.assertEqual(prof.model_id, "deepseek-v4.1-flash-1017")
            self.assertEqual(prof.display_name, "DeepSeek V4.1 Flash (1214)")
            self.assertEqual(prof.tier, "daily_driver")
            self.assertEqual(prof.supported_efforts, ("low", "medium", "high"))
            self.assertFalse(prof.cua_enabled)

        self.assertIn("deepseek-v4.1-flash-1017", reg.active_route_models)
        self.assertIn("deepseek-v4.1-flash-1017", reg.qa_route_models)
        self.assertIn("gemini-carbon", reg.qa_route_models)
        self.assertNotIn("gemini-neon", reg.qa_route_models)

        ev = evidence("deepseek-v4.1-flash-1214")
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev["version"], "4.1")
        self.assertEqual(ev["score"], 61.1)

    def test_ac05_pool_pacing_expiring_throttling_and_low_skip(self) -> None:
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        # 5h window with 25% left resetting in 30 minutes -> use_it_or_lose_it
        expiring_row = {
            "metrics": [
                {
                    "minutes": 300,
                    "label": "5 小时",
                    "value": 25.0,
                    "unit": "%",
                    "historical": False,
                    "reset": (now + timedelta(minutes=30)).isoformat(),
                },
                {
                    "minutes": 10080,
                    "label": "每周",
                    "value": 70.0,
                    "unit": "%",
                    "historical": False,
                    "reset": (now + timedelta(days=4)).isoformat(),
                },
            ]
        }
        p_exp = pool_pacing("work_codex", expiring_row, now=now)
        self.assertEqual(p_exp["pacing_tag"], "use_it_or_lose_it")
        self.assertTrue(p_exp["use_it_or_lose_it"])
        self.assertFalse(p_exp["hard_skip"])

        # <10% remaining -> low_skip
        low_row = {
            "metrics": [
                {
                    "minutes": 300,
                    "label": "5 小时",
                    "value": 8.0,
                    "unit": "%",
                    "historical": False,
                    "reset": (now + timedelta(hours=3)).isoformat(),
                }
            ]
        }
        p_low = pool_pacing("work_codex", low_row, now=now)
        self.assertEqual(p_low["pacing_tag"], "low_skip")
        self.assertTrue(p_low["hard_skip"])
        self.assertTrue(p_low["brownout"])

        # Weekly window burned fast (30% left with 85% of week remaining -> pace ~0.35 < 0.7) -> throttling
        fast_burn_row = {
            "metrics": [
                {
                    "minutes": 300,
                    "label": "5 小时",
                    "value": 80.0,
                    "unit": "%",
                    "historical": False,
                    "reset": (now + timedelta(hours=4)).isoformat(),
                },
                {
                    "minutes": 10080,
                    "label": "每周",
                    "value": 30.0,
                    "unit": "%",
                    "historical": False,
                    "reset": (now + timedelta(days=6)).isoformat(),
                },
            ]
        }
        p_thr = pool_pacing("work_codex", fast_burn_row, now=now)
        self.assertEqual(p_thr["pacing_tag"], "throttling")
        self.assertTrue(p_thr["brownout"])

    def test_ac05_and_ac06_smart_plan_pacing_cross_pool_and_budget_projection(self) -> None:
        with TemporaryDirectory(ignore_cleanup_errors=True) as td:
            engine = V1ControlEngine(
                Path(td) / "v1.sqlite",
                enable_codex_dispatch=True,
                enable_deepseek_dispatch=True,
                enable_flagship_models=True,
            )
            self.addCleanup(engine.close)
            for p in ("gemini", "work_codex", "deepseek"):
                engine.set_pool_state(pool_id=p, availability="AVAILABLE", max_slots=2, ttl_seconds=600)
            task = engine.create_task(
                actor="leader",
                objective="Implement feature and run tests",
                repo_ref="sample",
                base_sha="a" * 40,
                verify_cmd_id="test_resource_filters",
            )
            now = datetime.now(timezone.utc)

            # AC-05: work_codex has 25% 5h left expiring in 30m (use_it_or_lose_it);
            # gemini has 85% left expiring in 4.5h; deepseek has 15 CNY wallet.
            # Smart mode should prioritize work_codex (use_it_or_lose_it) for dev and cross-pool reviewer!
            metrics_expiring = {
                "work_codex": {
                    "metrics": [
                        {"minutes": 300, "value": 25.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(minutes=30)).isoformat()},
                        {"minutes": 10080, "value": 75.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(days=4)).isoformat()},
                    ]
                },
                "gemini": {
                    "metrics": [
                        {"minutes": 300, "value": 85.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(hours=4, minutes=30)).isoformat()},
                        {"minutes": 10080, "value": 85.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(days=5)).isoformat()},
                    ]
                },
                "deepseek": {
                    "metrics": [{"label": "可用余额", "value": 15.0, "unit": "CNY", "historical": False}]
                },
            }
            res_exp = plan(
                engine,
                task,
                PlanInput(task_id=task["task_id"], kind="bugfix", mode="smart"),
                readings=metrics_expiring,
                now=now,
            )
            self.assertFalse(res_exp["blockers"], res_exp)
            dev_prof = engine.profiles.get(res_exp["model"])
            rev_prof = engine.profiles.get(res_exp["reviewer"])
            assert dev_prof is not None and rev_prof is not None
            self.assertEqual(dev_prof.pool, "work_codex")
            self.assertNotEqual(dev_prof.pool, rev_prof.pool)
            self.assertEqual(res_exp["recommended_dev_effort"], "medium")
            self.assertIn(res_exp["recommended_qa_effort"], ("medium", "high"))

            # AC-06: work_codex has only 13% weekly left (combined dev+qa in same pool would dip <10%),
            # gemini is at 8% (<10% hard skip!), deepseek has 15 CNY.
            # Smart mode must NOT pair work_codex dev with work_codex reviewer — must cross-pool with deepseek!
            metrics_tight = {
                "work_codex": {
                    "metrics": [
                        {"minutes": 300, "value": 13.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(hours=3)).isoformat()},
                        {"minutes": 10080, "value": 13.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(days=3)).isoformat()},
                    ]
                },
                "gemini": {
                    "metrics": [
                        {"minutes": 300, "value": 8.0, "unit": "%", "historical": False,
                         "reset": (now + timedelta(hours=3)).isoformat()},
                    ]
                },
                "deepseek": {
                    "metrics": [{"label": "可用余额", "value": 15.0, "unit": "CNY", "historical": False}]
                },
            }
            res_tight = plan(
                engine,
                task,
                PlanInput(task_id=task["task_id"], kind="bugfix", mode="smart"),
                readings=metrics_tight,
                now=now,
            )
            self.assertFalse(res_tight["blockers"], res_tight)
            dev_p2 = engine.profiles.get(res_tight["model"])
            rev_p2 = engine.profiles.get(res_tight["reviewer"])
            assert dev_p2 is not None and rev_p2 is not None
            self.assertNotEqual(dev_p2.pool, "gemini")
            self.assertNotEqual(rev_p2.pool, "gemini")
            self.assertNotEqual(dev_p2.pool, rev_p2.pool)
            self.assertEqual({dev_p2.pool, rev_p2.pool}, {"work_codex", "deepseek"})

    def test_ac07_tier_ceiling_persistence_enforcement_and_stage_effort(self) -> None:
        with TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db_path = Path(td) / "v1.sqlite"
            engine = V1ControlEngine(db_path, enable_codex_dispatch=True, enable_deepseek_dispatch=True)
            engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
            task = engine.create_task(actor="owner", objective="Ceiling test")

            # Set tier + max_effort_ceiling="medium" on gpt-6.2-sol
            toggled = engine.toggle_model_enabled(
                actor="owner",
                model_id="gpt-6.2-sol",
                tier="heavy_hitter",
                max_effort_ceiling="medium",
            )
            self.assertEqual(toggled["tier"], "heavy_hitter")
            self.assertEqual(toggled["max_effort_ceiling"], "medium")

            # Dispatching with effort="high" above ceiling must fail 403 EFFORT_ABOVE_CEILING
            with self.assertRaises(EngineError) as ctx:
                engine.dispatch_attempt(
                    actor="owner",
                    task_id=task["task_id"],
                    dispatch_id="ceil-deny-01",
                    model="gpt-6.2-sol",
                    effort="high",
                    client_entrypoint="codex_cli_exec",
                )
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(ctx.exception.code, "EFFORT_ABOVE_CEILING")

            # Escalating effort from medium must stay clamped at ceiling ("medium")
            sol_prof = engine.profiles.get("gpt-6.2-sol")
            assert sol_prof is not None
            self.assertEqual(escalate_effort("medium", sol_prof), "medium")

            # Stage effort policy: sol supports (medium, high) so L0 clamps to lowest supported ("medium"),
            # while DeepSeek supports (low, medium, high) so L0 resolves to "low"; L2/QA clamped to ceiling=medium
            self.assertEqual(resolve_stage_effort(sol_prof, stage="dev", lane="L0_READONLY"), "medium")
            dsh_prof = engine.profiles.get("deepseek-v4.1-flash-1214")
            assert dsh_prof is not None
            self.assertEqual(resolve_stage_effort(dsh_prof, stage="dev", lane="L0_READONLY"), "low")
            self.assertEqual(resolve_stage_effort(sol_prof, stage="dev", lane="L1_STANDARD"), "medium")
            self.assertEqual(resolve_stage_effort(sol_prof, stage="qa", lane="L1_STANDARD"), "medium")

            # Persistence across restart
            engine.close()
            reloaded = V1ControlEngine(db_path, enable_codex_dispatch=True, enable_deepseek_dispatch=True)
            self.addCleanup(reloaded.close)
            sol_reloaded = reloaded.profiles.get("gpt-6.2-sol")
            assert sol_reloaded is not None
            self.assertEqual(sol_reloaded.tier, "heavy_hitter")
            self.assertEqual(sol_reloaded.max_effort_ceiling, "medium")

            # Clearing ceiling with "" re-enables high effort and stage QA=high
            cleared = reloaded.toggle_model_enabled(
                actor="owner",
                model_id="gpt-6.2-sol",
                max_effort_ceiling="",
            )
            self.assertEqual(cleared["max_effort_ceiling"], "")
            sol_cleared = reloaded.profiles.get("gpt-6.2-sol")
            assert sol_cleared is not None
            self.assertEqual(escalate_effort("medium", sol_cleared), "high")
            self.assertEqual(resolve_stage_effort(sol_cleared, stage="qa", lane="L1_STANDARD"), "high")
            self.assertEqual(
                resolve_stage_effort(sol_cleared, stage="plan", lane="L1_STANDARD", brownout=True),
                "medium",
            )
            self.assertEqual(
                resolve_stage_effort(sol_cleared, stage="dev", lane="L2_HIGH_RISK", brownout=True),
                "high",
            )

    def test_subscription_advice_includes_pacing_and_tier(self) -> None:
        now = datetime.now(timezone.utc)
        reg = load_model_profiles(enable_deepseek_dispatch=True, enable_codex_dispatch=True)
        pools = {
            "work_codex": {
                "metrics": [
                    {"minutes": 300, "value": 20.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(minutes=25)).isoformat()},
                ]
            },
            "deepseek": {
                "metrics": [{"label": "可用余额", "value": 12.0, "unit": "CNY", "historical": False}]
            },
        }
        advice = subscription_advice(pools, reg)
        self.assertEqual(advice["pools"]["work_codex"]["pacing"]["pacing_tag"], "use_it_or_lose_it")
        self.assertEqual(advice["pools"]["work_codex"]["usage"], "临期优先")
        dsh_info = advice["models"]["deepseek-v4.1-flash-1017"]
        self.assertEqual(dsh_info["tier"], "daily_driver")
        self.assertTrue(dsh_info["review"])
        self.assertFalse(dsh_info["cua_enabled"])


class P1DeepSeekHeadlessAutoPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo_path, self.base_sha = _init_git_repo(self.root)
        self.obs_path = self.root / "quota-observations.json"
        collect_and_write_deepseek_observation(
            self.obs_path,
            api_key="sk-p1-fixture-key-123456",
            secret=COLLECTOR_SECRET,
            ttl_seconds=600,
            checked_at=datetime.now(timezone.utc),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "50.00"}],
            },
        )
        self.engine = V1ControlEngine(
            self.root / "v1.sqlite",
            quota_observations_path=self.obs_path,
            collector_secret=COLLECTOR_SECRET,
            enable_codex_dispatch=True,
            enable_deepseek_dispatch=True,
        )
        self.addCleanup(self.engine.close)
        self.engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        self.engine.set_pool_state(pool_id="deepseek", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        self.budget = BudgetGate(
            self.root / "budget.sqlite",
            self.obs_path,
            collector_secret=COLLECTOR_SECRET,
        )
        self.addCleanup(self.budget.close)
        self.orch = V1Orchestrator(
            engine=self.engine,
            worktrees_root=self.root / "worktrees",
            evidence_root=self.root / "evidence",
            repo_paths={"demo": self.repo_path, str(self.repo_path): self.repo_path},
            allowed_commands={"check_app": (sys.executable, "check_app.py")},
        )

    def test_zero_slot_leak_when_deepseek_headless_runner_not_enabled(self) -> None:
        dsh_closed = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=DeepSeekWakeStore(self.root / "dsh_closed.sqlite"),
            budget_gate=self.budget,
            dsh_bin="dsh.cmd",
            sessions_dir=self.root / "dsh_sessions",
            runner=None,
        )
        self.assertFalse(dsh_closed.is_headless_ready())
        state = SimpleNamespace(codex_adapter=None, deepseek_adapter=dsh_closed)
        auto_qa, auto_rework = build_scheduler_dispatchers(
            app_state_getter=lambda: state,
            engine=self.engine,
            orchestrator=self.orch,
            deepseek_adapter=dsh_closed,
        )
        task = self.engine.create_task(
            actor="owner",
            objective="Test zero slot leak",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="check_app",
            preapproved_reviewer_model="deepseek-v4.1-flash-1214",
        )

        qa_res = asyncio.run(
            auto_qa(
                task=task,
                attempt_id="att-fake",
                commit_sha=self.base_sha,
                reviewer_model="deepseek-v4.1-flash-1214",
                reviewer_effort="medium",
                dispatch_id="qa-noleak-01",
            )
        )
        self.assertTrue(qa_res.get("escalated"))
        self.assertEqual(qa_res.get("code"), "EXECUTION_ADMISSION_REQUIRED")
        self.assertEqual(self.engine.list_attempts(task_id=task["task_id"]), [])

        rw_res = asyncio.run(
            auto_rework(
                task=task,
                failed_attempt_id="att-fake",
                dev_attempt={"model_id": "deepseek-v4.1-flash-1017", "commit_sha": self.base_sha},
                trigger_event="VERIFICATION_FAILED",
                trigger_payload={"reason": "test"},
                next_effort="high",
                rework_index=1,
                dispatch_id="rw-noleak-01",
            )
        )
        self.assertTrue(rw_res.get("escalated"))
        self.assertEqual(rw_res.get("code"), "EXECUTION_ADMISSION_REQUIRED")
        self.assertEqual(self.engine.list_attempts(task_id=task["task_id"]), [])

    def test_attested_harness_identity_gate_for_headless_runner(self) -> None:
        raw_id_a = "A" * 43 + "="
        raw_id_b = "B" * 43 + "="
        pinned = client_ref("harness", {"identity": raw_id_a}, COLLECTOR_SECRET)
        strict_engine = V1ControlEngine(
            self.root / "strict.sqlite",
            quota_observations_path=self.obs_path,
            collector_secret=COLLECTOR_SECRET,
            expected_pool_accounts={"deepseek": pinned},
            require_attested_quota=True,
            enable_deepseek_dispatch=True,
        )
        self.addCleanup(strict_engine.close)
        now = datetime.now(timezone.utc)
        row = {
            "pool_id": "deepseek",
            "provider": "deepseek_api",
            "client_app": "deepseek_harness",
            "account_ref": pinned,
            "source": "collector:deepseek_wallet",
            "balance_cny": 12.5,
            "checked_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=120)).isoformat(),
            "ttl_seconds": 120,
            "identity_basis": "harness_profile",
        }
        strict_engine.direct_rows = {"deepseek": {**row, "signature": sign_observation("deepseek", row, COLLECTOR_SECRET)}}

        unattested = DeepSeekHarnessAdapter(
            engine=strict_engine,
            state_store=DeepSeekWakeStore(self.root / "dsh_unatt.sqlite"),
            budget_gate=self.budget,
            dsh_bin="dsh.cmd",
            sessions_dir=self.root / "dsh_sessions",
            runner=lambda *a, **k: None,
            attested_harness_runner=False,
        )
        self.assertFalse(unattested.is_headless_ready())
        self.assertIn("ACCOUNT_UNVERIFIED", unattested.wake_blockers())

        # Without harness_identity_probe, attested_harness_runner alone is NOT headless-ready!
        no_probe = DeepSeekHarnessAdapter(
            engine=strict_engine,
            state_store=DeepSeekWakeStore(self.root / "dsh_noprobe.sqlite"),
            budget_gate=self.budget,
            dsh_bin="dsh.cmd",
            sessions_dir=self.root / "dsh_sessions",
            runner=lambda *a, **k: None,
            attested_harness_runner=True,
            harness_identity_probe=None,
        )
        self.assertFalse(no_probe.is_headless_ready())

        # With live harness_identity_probe matching pinned account -> ready & live_probe passes!
        current_id = {"identity": raw_id_a}
        attested = DeepSeekHarnessAdapter(
            engine=strict_engine,
            state_store=DeepSeekWakeStore(self.root / "dsh_att.sqlite"),
            budget_gate=self.budget,
            dsh_bin="dsh.cmd",
            sessions_dir=self.root / "dsh_sessions",
            runner=lambda *a, **k: None,
            attested_harness_runner=True,
            harness_identity_probe=lambda: dict(current_id),
        )
        self.assertTrue(attested.is_headless_ready())
        self.assertTrue(attested._has_attested_harness_identity(live_probe=True))
        self.assertNotIn("ACCOUNT_UNVERIFIED", attested.wake_blockers())

        # If Harness switches to a different logged-in account -> live_probe immediately fails!
        current_id["identity"] = raw_id_b
        self.assertFalse(attested._has_attested_harness_identity(live_probe=True))

    def test_cross_vendor_codex_dev_to_deepseek_headless_auto_qa_pass(self) -> None:
        """Full unattended loop: Codex writes & commits -> Scheduler verifies -> DeepSeek Headless auto-QA PASS."""
        dsh_calls: list[list[str]] = []

        def fake_dsh_runner(cmd, cwd=None, **_kwargs):
            dsh_calls.append(list(cmd))
            reviewed_sha = _run_git(Path(cwd), "rev-parse", "HEAD")
            verdict_json = json.dumps({"verdict": "PASS", "checked_sha": reviewed_sha, "findings": []})
            msg = f"Reviewed candidate cleanly.\n```json\n{verdict_json}\n```"
            stdout = "\n".join(
                [
                    json.dumps({"type": "session", "sessionId": "dsh-qa-sess-01"}),
                    json.dumps({"type": "message", "text": msg}),
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        dsh_adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=DeepSeekWakeStore(self.root / "dsh_qa.sqlite"),
            budget_gate=self.budget,
            dsh_bin="dsh.cmd",
            sessions_dir=self.root / "dsh_sessions",
            runner=fake_dsh_runner,
        )
        state = SimpleNamespace(codex_adapter=None, deepseek_adapter=dsh_adapter, codex_bg_tasks=set())
        auto_qa, auto_rework = build_scheduler_dispatchers(
            app_state_getter=lambda: state,
            engine=self.engine,
            orchestrator=self.orch,
            deepseek_adapter=dsh_adapter,
        )
        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orch,
            auto_qa_dispatcher=auto_qa,
            auto_rework_dispatcher=auto_rework,
            enable_toast=False,
        )

        task = self.engine.create_task(
            actor="owner",
            objective="Set VALUE = 2",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="check_app",
            preapproved_reviewer_model="deepseek-v4.1-flash-1214",
            preapproved_reviewer_effort="medium",
            max_auto_reworks=1,
            in_scope_paths=["app.py"],
        )
        # Simulate Codex dev attempt completing and submitting valid commit
        disp = self.engine.dispatch_attempt(
            actor="owner",
            task_id=task["task_id"],
            dispatch_id="codex-dev-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
        )
        dev_att = disp["attempt"]
        wt = self.orch.prepare_worktree_for_attempt(task=task, attempt=dev_att)
        assert wt is not None
        (Path(wt["worktree_path"]) / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.engine.record_attempt_param_evidence(
            attempt_id=dev_att["attempt_id"],
            dispatch_id=dev_att["dispatch_id"],
            observed_model="gpt-6.2-sol",
            observed_effort="medium",
            observed_provider="openai",
            evidence_ref="codex://dev-01",
            source="codex_cli_adapter",
        )
        submitted = self.engine.submit_codex_worktree(
            task_id=task["task_id"],
            attempt_id=dev_att["attempt_id"],
            dispatch_id=dev_att["dispatch_id"],
            report_id="codex-dev-rep-01",
            submit_fn=lambda: self.orch.worktree_manager.submit_attempt_worktree(
                repo_path=wt["repo_path"],
                worktree_path=wt["worktree_path"],
                base_sha=wt["base_sha"],
            ),
            payload={"summary": "updated VALUE to 2"},
            evidence_ref="codex-exit://dev-01",
        )
        self.assertEqual(submitted["outcome"], "RECORDED")

        dsh_receipt = {
            "evidence_found": True,
            "session_id": "dsh-qa-sess-01",
            "observed_provider": "deepseek-account",
            "observed_model": "deepseek-flash",
            "observed_effort": "medium",
            "observed_cost_cny": 0.02,
            "evidence_ref": "dsh-session://dsh-qa-sess-01#seq=1",
        }

        async def _run_pipeline():
            with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=dsh_receipt):
                sched.start(reclaim_on_startup=False)
                try:
                    await_res = await sched.await_tasks([task["task_id"]], timeout_s=15.0)
                    if state.codex_bg_tasks:
                        await asyncio.gather(*list(state.codex_bg_tasks), return_exceptions=True)
                    return await_res
                finally:
                    await sched.stop()

        res = asyncio.run(_run_pipeline())
        self.assertFalse(res["timed_out"], res)
        self.assertIn(task["task_id"], res["settled_task_ids"])
        self.assertEqual(res["tasks"][task["task_id"]]["settled_reason"], "QA_PASSED")
        self.assertEqual(len(dsh_calls), 1)
        self.assertIn("--permission-mode", dsh_calls[0])
        self.assertEqual(dsh_calls[0][dsh_calls[0].index("--permission-mode") + 1], "read-only")

        final_task = self.engine.get_task(task["task_id"])
        self.assertEqual(final_task["status"], "VERIFIED")
        review = self.engine.review_constraints(final_task)
        self.assertTrue(review["passed"], review)
        self.assertFalse(review["rejected"])

        # Owner approve_merge must now succeed using DeepSeek's managed QA verdict!
        merged = self.engine.approve_merge(
            actor="owner",
            task_id=task["task_id"],
            attempt_id=final_task["verified_attempt_id"],
            commit_sha=final_task["verified_commit_sha"],
            evidence_ref=final_task["verified_evidence_ref"],
            merged_sha=final_task["verified_commit_sha"],
            reason="Verified by DeepSeek 1214 independent QA",
        )
        self.assertEqual(merged["status"], "MERGED")

    def test_cross_vendor_deepseek_dev_rework_and_codex_auto_qa_pass(self) -> None:
        """Unattended loop: DeepSeek fails verification -> auto-rework (escalated effort) -> Codex auto-QA PASS."""
        dsh_round = {"n": 0}
        codex_calls: list[list[str]] = []

        def fake_dsh_runner(cmd, cwd=None, **_kwargs):
            dsh_round["n"] += 1
            sid = f"dsh-dev-sess-{dsh_round['n']:02d}"
            # Round 1 writes wrong value (VALUE = 99) -> check_app fails -> auto-rework escalates effort to high
            # Round 2 writes correct value (VALUE = 2) -> check_app passes -> Codex QA PASS!
            val = 99 if dsh_round["n"] == 1 else 2
            (Path(cwd) / "app.py").write_text(f"VALUE = {val}\n", encoding="utf-8")
            stdout = "\n".join(
                [
                    json.dumps({"type": "session", "sessionId": sid}),
                    json.dumps({"type": "message", "text": f"Updated app.py VALUE={val}"}),
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        def fake_codex_runner(cmd, cwd=None, **_kwargs):
            codex_calls.append(list(cmd))
            reviewed_sha = _run_git(Path(cwd), "rev-parse", "HEAD")
            verdict_json = json.dumps({"verdict": "PASS", "checked_sha": reviewed_sha, "findings": []})
            msg = f"Codex QA passed.\n```json\n{verdict_json}\n```"
            stdout = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "codex-qa-thr-01"}),
                    json.dumps({"type": "turn.started"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}),
                    json.dumps({"type": "turn.completed"}),
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        def fake_dsh_receipt(*, session_id="", **_kwargs):
            eff = "medium" if session_id.endswith("01") else "high"
            return {
                "evidence_found": True,
                "session_id": session_id,
                "observed_provider": "deepseek-account",
                "observed_model": "deepseek-flash",
                "observed_effort": eff,
                "observed_cost_cny": 0.03,
                "evidence_ref": f"dsh-session://{session_id}#seq=1",
            }

        dsh_adapter = DeepSeekHarnessAdapter(
            engine=self.engine,
            state_store=DeepSeekWakeStore(self.root / "dsh_rw.sqlite"),
            budget_gate=self.budget,
            dsh_bin="dsh.cmd",
            sessions_dir=self.root / "dsh_sessions",
            runner=fake_dsh_runner,
        )
        codex_adapter = CodexCliAdapter(
            engine=self.engine,
            state_store=CodexWakeStore(self.root / "codex_qa.sqlite"),
            codex_exe="codex.cmd",
            sessions_dir=self.root / "codex_sessions",
            runner=fake_codex_runner,
        )
        state = SimpleNamespace(codex_adapter=codex_adapter, deepseek_adapter=dsh_adapter, codex_bg_tasks=set())
        auto_qa, auto_rework = build_scheduler_dispatchers(
            app_state_getter=lambda: state,
            engine=self.engine,
            orchestrator=self.orch,
            codex_adapter=codex_adapter,
            deepseek_adapter=dsh_adapter,
        )
        sched = PipelineScheduler(
            self.engine,
            orchestrator=self.orch,
            auto_qa_dispatcher=auto_qa,
            auto_rework_dispatcher=auto_rework,
            enable_toast=False,
        )

        task = self.engine.create_task(
            actor="owner",
            objective="Fix VALUE to 2",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="check_app",
            preapproved_reviewer_model="gpt-6.2-sol",
            preapproved_reviewer_effort="medium",
            max_auto_reworks=1,
            in_scope_paths=["app.py"],
        )

        # Round 1: DeepSeek dev dispatched at effort="medium"
        disp = self.engine.dispatch_attempt(
            actor="owner",
            task_id=task["task_id"],
            dispatch_id="dsh-dev-01",
            model="deepseek-v4.1-flash-1214",
            effort="medium",
            client_entrypoint="deepseek_harness_headless",
        )
        dev_att = disp["attempt"]
        wt = self.orch.prepare_worktree_for_attempt(task=task, attempt=dev_att)
        assert wt is not None

        codex_receipt = {
            "evidence_found": True,
            "thread_id": "codex-qa-thr-01",
            "observed_model": "gpt-6.2-sol",
            "observed_effort": "medium",
            "observed_provider": "openai",
            "evidence_ref": "codex-session://codex-qa-thr-01",
        }

        async def _run_full():
            with (
                patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", side_effect=fake_dsh_receipt),
                patch("meowteam.v1.codex_adapter.extract_codex_param_evidence", return_value=codex_receipt),
            ):
                res1 = dsh_adapter.trigger_attempt(
                    task_id=task["task_id"],
                    attempt_id=dev_att["attempt_id"],
                    dispatch_id=dev_att["dispatch_id"],
                    prompt="Set VALUE=2",
                    workspace_path=wt["worktree_path"],
                    entrypoint="deepseek_harness_headless",
                    model_id=dev_att["model_id"],
                    effort="medium",
                    permission_mode="workspace-write",
                )
                self.assertEqual(res1["outcome"], "COMPLETED", res1)
                self.engine.submit_deepseek_worktree(
                    task_id=task["task_id"],
                    attempt_id=dev_att["attempt_id"],
                    dispatch_id=dev_att["dispatch_id"],
                    report_id="dsh-dev-rep-01",
                    submit_fn=lambda: self.orch.worktree_manager.submit_attempt_worktree(
                        repo_path=wt["repo_path"],
                        worktree_path=wt["worktree_path"],
                        base_sha=wt["base_sha"],
                    ),
                    payload={"summary": "round 1"},
                    evidence_ref="dsh-exit://01",
                )

                sched.start(reclaim_on_startup=False)
                try:
                    await_res = await sched.await_tasks([task["task_id"]], timeout_s=20.0)
                    if state.codex_bg_tasks:
                        await asyncio.gather(*list(state.codex_bg_tasks), return_exceptions=True)
                    return await_res
                finally:
                    await sched.stop()

        res = asyncio.run(_run_full())
        self.assertFalse(res["timed_out"], res)
        self.assertIn(task["task_id"], res["settled_task_ids"])
        self.assertEqual(res["tasks"][task["task_id"]]["settled_reason"], "QA_PASSED")
        self.assertEqual(dsh_round["n"], 2)
        self.assertEqual(len(codex_calls), 1)

        attempts = self.engine.list_attempts(task_id=task["task_id"])
        # Verify rework attempt escalated DeepSeek effort from medium -> high
        dsh_attempts = [a for a in attempts if a["pool_id"] == "deepseek"]
        self.assertEqual(len(dsh_attempts), 2)
        self.assertEqual({a["effort"] for a in dsh_attempts}, {"medium", "high"})

        final_task = self.engine.get_task(task["task_id"])
        self.assertEqual(final_task["status"], "VERIFIED")
        self.assertEqual(final_task["auto_rework_count"], 1)
        self.assertTrue(self.engine.review_constraints(final_task)["passed"])

    def test_r2_sol_blockers_regression_suite(self) -> None:
        """Cover Sol R1 Blockers 2/3/4/5 and Non-Blocking 1/2/3."""
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)

        # NB-1: Expiring 5h window MUST NOT be marked use_it_or_lose_it if a long window is throttling!
        throttled_expiring = {
            "metrics": [
                {"minutes": 300, "value": 25.0, "unit": "%", "historical": False,
                 "reset": (now + timedelta(minutes=30)).isoformat()},
                {"minutes": 10080, "value": 30.0, "unit": "%", "historical": False,
                 "reset": (now + timedelta(days=6)).isoformat()},
            ]
        }
        p_nb1 = pool_pacing("work_codex", throttled_expiring, now=now)
        self.assertEqual(p_nb1["pacing_tag"], "throttling")
        self.assertFalse(p_nb1["use_it_or_lose_it"])

        # Blocker 4: When only same-pool reviewer exists and combined budget dips <10% (13% - 5% - 3% = 5% < 10%),
        # team_plan MUST add a top-level blocker so infeasible execution cannot start!
        eng_b4 = V1ControlEngine(
            self.root / "b4.sqlite",
            enable_codex_dispatch=True,
            enable_deepseek_dispatch=False,
        )
        self.addCleanup(eng_b4.close)
        eng_b4.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        eng_b4.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        t_b4 = eng_b4.create_task(
            actor="owner",
            objective="Tight budget feasibility",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="check_app",
        )
        tight_only = {
            "work_codex": {
                "metrics": [
                    {"minutes": 300, "value": 13.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(hours=3)).isoformat()},
                    {"minutes": 10080, "value": 13.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(days=3)).isoformat()},
                ]
            },
            "gemini": {
                "metrics": [
                    {"minutes": 300, "value": 5.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(hours=3)).isoformat()},
                ]
            },
        }
        plan_b4 = plan(
            eng_b4,
            t_b4,
            PlanInput(task_id=t_b4["task_id"], kind="bugfix", mode="smart"),
            readings=tight_only,
            now=now,
        )
        self.assertTrue(plan_b4["blockers"], f"Expected feasibility blocker, got {plan_b4}")

        # Blocker 4 (weighted mode): Gemini at 13% (same-pool unsafe) while Codex is healthy (80%).
        # Weighted mode must skip same-pool gemini-hydrogen and fall through to cross-pool gpt-6.2-sol!
        weighted_cross_readings = {
            "gemini": {
                "metrics": [
                    {"minutes": 300, "value": 13.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(hours=3)).isoformat()},
                    {"minutes": 10080, "value": 13.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(days=3)).isoformat()},
                ]
            },
            "work_codex": {
                "metrics": [
                    {"minutes": 300, "value": 80.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(hours=3)).isoformat()},
                    {"minutes": 10080, "value": 80.0, "unit": "%", "historical": False,
                     "reset": (now + timedelta(days=4)).isoformat()},
                ]
            },
        }
        plan_b4_w = plan(
            eng_b4,
            t_b4,
            PlanInput(
                task_id=t_b4["task_id"],
                kind="bugfix",
                mode="weighted",
                weights={
                    "gemini-neon": dict(leader=100, execute=100, qa=0),
                    "gemini-hydrogen": dict(leader=50, execute=0, qa=100),
                    "gpt-6.2-sol": dict(leader=80, execute=70, qa=80),
                },
            ),
            readings=weighted_cross_readings,
            now=now,
        )
        self.assertFalse(plan_b4_w["blockers"], plan_b4_w)
        self.assertEqual(plan_b4_w["model"], "gemini-neon")
        self.assertEqual(plan_b4_w["reviewer"], "gpt-6.2-sol")

        # Blocker 5: escalate_effort MUST clamp historical xhigh/max down to max_effort_ceiling!
        eng_b4.toggle_model_enabled(actor="owner", model_id="gpt-6.3-astra", max_effort_ceiling="high")
        astra_prof = eng_b4.profiles.get("gpt-6.3-astra")
        assert astra_prof is not None
        self.assertEqual(escalate_effort("xhigh", astra_prof), "high")
        self.assertEqual(escalate_effort("max", astra_prof), "high")

        # NB-3: require_deepseek_write_submission rejects missing stop_confirmation AND rejects QA attempts
        t_nb3 = self.engine.create_task(actor="owner", objective="Stop confirm guard")
        att_nb3 = self.engine.dispatch_attempt(
            actor="owner",
            task_id=t_nb3["task_id"],
            dispatch_id="dsh-nostop-01",
            model="deepseek-v4.1-flash-1214",
            effort="medium",
            client_entrypoint="deepseek_harness_headless",
        )["attempt"]
        self.engine.record_attempt_param_evidence(
            attempt_id=att_nb3["attempt_id"],
            dispatch_id=att_nb3["dispatch_id"],
            observed_model="deepseek-v4.1-flash-1214",
            observed_effort="medium",
            observed_provider="deepseek-account",
            evidence_ref="dsh://nb3",
            source="deepseek_harness_adapter",
        )
        with self.assertRaises(EngineError) as stop_ctx:
            self.engine.require_deepseek_write_submission(
                task_id=t_nb3["task_id"],
                attempt_id=att_nb3["attempt_id"],
                dispatch_id=att_nb3["dispatch_id"],
            )
        self.assertEqual(stop_ctx.exception.code, "STOP_CONFIRMATION_REQUIRED")
        self.engine.fail_attempt(
            attempt_id=att_nb3["attempt_id"],
            dispatch_id=att_nb3["dispatch_id"],
            reason="cleanup",
        )

        # Blocker 2 & 3 over HTTP hub:
        # (a) Manual QA to DeepSeek when runner=None -> 503 with ZERO attempts created and ZERO slots occupied!
        # (b) Write task where DeepSeek makes no changes -> FAILED (NOT RECONCILING), 0 slots occupied!
        # (c) NB-2: 1214 model string in settlement receipt is accepted!
        owner_tok = "p1-r2-owner-token-" + "x" * 32
        origin = "http://127.0.0.1:8770"
        hub_dir = self.root / "hub_r2"
        app_closed = build_hub(
            (),
            state_dir=hub_dir,
            owner_token=owner_tok,
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            require_attested_quota=False,
            v1_quota_observations_path=self.obs_path,
            repo_paths={"demo": self.repo_path},
            enable_codex_dispatch=True,
            enable_deepseek_dispatch=True,
        )
        with TestClient(
            app_closed,
            base_url=origin,
            headers={"Origin": origin, "Authorization": "Bearer " + owner_tok},
        ) as client:
            t_qa = client.post(
                "/api/v1/engine/tasks",
                json={"objective": "Manual QA precheck", "repo_ref": "demo", "base_sha": self.base_sha},
            ).json()
            qa_resp = client.post(
                "/api/v1/engine/qa/dispatch",
                headers={"Idempotency-Key": "manual-dsh-qa-closed-01"},
                json={"task_id": t_qa["task_id"], "model": "deepseek-v4.1-flash-1214", "target_commit_sha": self.base_sha},
            )
            self.assertEqual(qa_resp.status_code, 503, qa_resp.text)
            self.assertEqual(app_closed.state.v1_engine.list_attempts(task_id=t_qa["task_id"]), [])
            self.assertEqual(app_closed.state.v1_engine.get_pool_state("deepseek")["in_use_slots"], 0)

            # B3 residual: Manual Codex QA when codex_exe is missing -> 503 with ZERO attempts created / slots occupied!
            app_closed.state.codex_adapter.codex_exe = ""
            codex_qa_resp = client.post(
                "/api/v1/engine/qa/dispatch",
                headers={"Idempotency-Key": "manual-codex-qa-noexe-01"},
                json={"task_id": t_qa["task_id"], "model": "gpt-6.2-sol", "target_commit_sha": self.base_sha},
            )
            self.assertEqual(codex_qa_resp.status_code, 503, codex_qa_resp.text)
            self.assertEqual(app_closed.state.v1_engine.list_attempts(task_id=t_qa["task_id"]), [])
            self.assertEqual(app_closed.state.v1_engine.get_pool_state("work_codex")["in_use_slots"], 0)

            # Now attach a fake DeepSeek runner returning NO file changes + observed_model="deepseek-v4.1-flash-1214"
            def noop_runner(cmd, **_kw):
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"type": "session", "sessionId": "dsh-noop-01"}),
                    stderr="",
                )

            app_closed.state.deepseek_adapter._runner = noop_runner
            app_closed.state.deepseek_adapter.dsh_bin = "dsh.cmd"
            receipt_1214 = {
                "evidence_found": True,
                "session_id": "dsh-noop-01",
                "observed_provider": "deepseek-account",
                "observed_model": "deepseek-v4.1-flash-1214",
                "observed_effort": "low",
                "observed_cost_cny": 0.01,
                "evidence_ref": "dsh-session://dsh-noop-01#seq=1",
            }
            t_noop = client.post(
                "/api/v1/engine/tasks",
                json={
                    "objective": "No-op write task",
                    "repo_ref": "demo",
                    "base_sha": self.base_sha,
                    "verify_cmd_id": "test_resource_filters",
                },
            ).json()
            with patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value=receipt_1214):
                disp_noop = client.post(
                    "/api/v1/engine/dispatch",
                    headers={"Idempotency-Key": "dsh-noop-write-01"},
                    json={"task_id": t_noop["task_id"], "model": "deepseek-v4.1-flash-1214", "effort": "low"},
                )
            self.assertEqual(disp_noop.status_code, 201, disp_noop.text)
            body_noop = disp_noop.json()
            self.assertEqual(body_noop["deepseek_dispatch"]["outcome"], "COMPLETED")
            self.assertEqual(body_noop["attempt"]["status"], "FAILED")
            self.assertEqual(app_closed.state.v1_engine.get_pool_state("deepseek")["in_use_slots"], 0)


if __name__ == "__main__":
    unittest.main()
