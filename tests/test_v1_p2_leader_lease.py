"""Offline tests for MeowAI 1.1 P2:
- Schema V9 leader_lease singleton table & migration
- AC-08: Single active leader lease, CAS acquisition, Owner force takeover, monotonic epoch fencing
  (409 STALE_LEADER_EPOCH across create_task / dispatch / qa_dispatch / propose_team / heartbeat)
- AC-09: Degraded scheduler-only continuity when leader lease expires (auto-verify + auto-QA still completes)
- P2-1: Standby succession order & compact (<1500 Token) battle snapshot via /api/v1/engine/leader/brief
- P2-2: Heterogeneous client execution-mode badges (⚡ 后台直跑 / 💬 会话接单)
- P2-3: Post-task model & effort performance metrics (/api/v1/engine/metrics)
- MCP tools: v1_get_leader_brief, v1_leader_lease, v1_get_metrics
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from meowteam.unified import build_hub
from meowteam.v1.codex_adapter import CodexCliAdapter, CodexWakeStore
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.hub_routes import build_scheduler_dispatchers
from meowteam.v1.migrations import CURRENT_SCHEMA_VERSION
from meowteam.v1.mcp_v1 import CockpitHubClient, build_v1_mcp
from meowteam.v1.orchestrator import V1Orchestrator
from meowteam.v1.scheduler import PipelineScheduler


ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "p2-offline-owner-token-" + "z" * 32
COLLECTOR_SECRET = b"p2-offline-collector-secret-32b!"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _init_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "p2@example.invalid")
    _git(repo, "config", "user.name", "P2 Test")
    (repo / "val.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "test_val.py").write_text("import val\nassert val.X == 2\nprint('PASS')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


class P2LeaderLeaseAndMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo_path, self.base_sha = _init_repo(self.root)
        self.now = 1_800_000_000.0

    def _owner_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        if extra:
            h.update(extra)
        return h

    def _bind_leader(self, client: TestClient, *, client_app: str, model_id: str, session_id: str) -> tuple[str, str]:
        # Issue scoped MCP binding first, then register as Owner-bound leader in org store
        r_bind = client.post(
            "/api/v1/cockpit/mcp/bindings",
            headers=self._owner_headers(),
            json={
                "client_app": client_app,
                "model_id": model_id,
                "session_id": session_id,
            },
        )
        self.assertEqual(r_bind.status_code, 201, r_bind.text)
        data = r_bind.json()
        binding_id, mcp_token = data["binding_id"], data["mcp_token"]
        r_org = client.post(
            "/api/hub/org/members",
            headers=self._owner_headers(),
            json={
                "member_id": f"ldr-{model_id}",
                "name": f"Leader {model_id}",
                "role": "leader",
                "client_kind": client_app,
                "model": model_id,
                "session_id": session_id,
                "mcp_binding_id": binding_id,
            },
        )
        self.assertIn(r_org.status_code, (200, 201), r_org.text)
        return binding_id, mcp_token

    def test_schema_v9_singleton_constraint_and_client_badges(self) -> None:
        engine = V1ControlEngine(self.root / "v9.sqlite", clock=lambda: self.now)
        self.addCleanup(engine.close)
        self.assertGreaterEqual(CURRENT_SCHEMA_VERSION, 9)
        self.assertEqual(engine.schema_version, CURRENT_SCHEMA_VERSION)

        # Singleton CHECK constraint prevents inserting a second lease row
        engine.get_leader_lease()
        with self.assertRaises(sqlite3.IntegrityError):
            with engine._tx() as conn:
                conn.execute(
                    "INSERT INTO leader_lease(singleton_id, updated_at) VALUES (2, '2026-12-14T00:00:00Z')"
                )

        caps = engine.get_client_capabilities()
        by_id = {ep["entrypoint_id"]: ep for ep in caps["entrypoints"]}
        self.assertTrue(by_id["codex_cli_exec"]["can_background_spawn"])
        self.assertFalse(by_id["codex_cli_exec"]["needs_active_session"])
        self.assertEqual(by_id["codex_cli_exec"]["badge_label"], "⚡ 后台直跑")
        self.assertTrue(by_id["deepseek_harness_headless"]["can_background_spawn"])
        self.assertEqual(by_id["deepseek_harness_headless"]["badge_label"], "⚡ 后台直跑")
        self.assertFalse(by_id["antigravity_agentapi"]["can_background_spawn"])
        self.assertTrue(by_id["antigravity_agentapi"]["needs_active_session"])
        self.assertEqual(by_id["antigravity_agentapi"]["badge_label"], "💬 会话接单")
        self.assertTrue(by_id["chatgpt_desktop_session"]["needs_active_session"])

    def test_ac08_single_active_leader_lease_handover_and_stale_epoch_fencing(self) -> None:
        app = build_hub(
            (),
            state_dir=self.root / "hub_ac08",
            owner_token=OWNER_TOKEN,
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            require_attested_quota=False,
            repo_paths={"demo": self.repo_path},
            enable_codex_dispatch=True,
            enable_deepseek_dispatch=True,
        )
        engine = app.state.v1_engine
        engine._clock = lambda: self.now
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=600)

        with TestClient(app, base_url=ORIGIN) as client:
            bid_a, tok_a = self._bind_leader(
                client, client_app="antigravity", model_id="gemini-neon", session_id="conv-leader-a"
            )
            bid_b, tok_b = self._bind_leader(
                client, client_app="chatgpt", model_id="gpt-6.2-sol", session_id="conv-leader-b"
            )
            hdr_a = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_a}"}
            hdr_b = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_b}"}

            # 1. Leader A acquires lease -> epoch = 1
            acq_a = client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=hdr_a,
                json={"ttl_seconds": 120.0, "handoff_note": "Gemini A taking shift"},
            )
            self.assertEqual(acq_a.status_code, 200, acq_a.text)
            self.assertEqual(acq_a.json()["outcome"], "ACQUIRED")
            self.assertEqual(acq_a.json()["lease"]["epoch"], 1)
            self.assertEqual(acq_a.json()["lease"]["holder_binding_id"], bid_a)

            # 2. Leader B cooperative acquire fails 409 LEADER_LEASE_HELD; force=True fails 403 AUTH_FAILED
            held = client.post("/api/v1/engine/leader/lease/acquire", headers=hdr_b, json={"ttl_seconds": 120.0})
            self.assertEqual(held.status_code, 409)
            self.assertEqual(held.json()["code"], "LEADER_LEASE_HELD")

            force_denied = client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=hdr_b,
                json={"ttl_seconds": 120.0, "force": True},
            )
            self.assertEqual(force_denied.status_code, 403)

            # 3. Leader A creates a task at epoch=1 -> succeeds!
            t1 = client.post(
                "/api/v1/engine/tasks",
                headers={**hdr_a, "X-Leader-Epoch": "1"},
                json={"objective": "Task by Leader A", "repo_ref": "demo", "base_sha": self.base_sha},
            )
            self.assertEqual(t1.status_code, 201, t1.text)
            tid = t1.json()["task_id"]

            # 4. Owner forces handover to Leader B -> epoch = 2!
            takeover = client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=self._owner_headers(),
                json={
                    "holder_binding_id": bid_b,
                    "holder_model_id": "gpt-6.2-sol",
                    "holder_client_app": "chatgpt",
                    "holder_session_id": "conv-leader-b",
                    "ttl_seconds": 120.0,
                    "force": True,
                    "handoff_note": "Gemini low quota; switched shift to Sol",
                },
            )
            self.assertEqual(takeover.status_code, 200, takeover.text)
            self.assertEqual(takeover.json()["outcome"], "TAKEN_OVER")
            self.assertEqual(takeover.json()["lease"]["epoch"], 2)
            self.assertEqual(takeover.json()["lease"]["holder_binding_id"], bid_b)

            # 5. AC-08: Stale Leader A is blocked with 409 STALE_LEADER_EPOCH across ALL write endpoints
            # (both WITH old X-Leader-Epoch: 1 and WITHOUT header!)
            for extra_hdr in ({"X-Leader-Epoch": "1"}, {}):
                r_create = client.post(
                    "/api/v1/engine/tasks",
                    headers={**hdr_a, **extra_hdr},
                    json={"objective": "Stale leader task"},
                )
                self.assertEqual((r_create.status_code, r_create.json()["code"]), (409, "STALE_LEADER_EPOCH"))

                r_disp = client.post(
                    "/api/v1/engine/dispatch",
                    headers={**hdr_a, "Idempotency-Key": f"stale-disp-{len(extra_hdr)}", **extra_hdr},
                    json={"task_id": tid, "model": "gemini-neon"},
                )
                self.assertEqual((r_disp.status_code, r_disp.json()["code"]), (409, "STALE_LEADER_EPOCH"))

                r_qa = client.post(
                    "/api/v1/engine/qa/dispatch",
                    headers={**hdr_a, "Idempotency-Key": f"stale-qa-{len(extra_hdr)}", **extra_hdr},
                    json={"task_id": tid, "model": "gemini-hydrogen", "target_commit_sha": self.base_sha},
                )
                self.assertEqual((r_qa.status_code, r_qa.json()["code"]), (409, "STALE_LEADER_EPOCH"))

                r_prop = client.post(
                    "/api/v1/engine/team/propose",
                    headers={**hdr_a, **extra_hdr},
                    json={
                        "task_id": tid,
                        "kind": "bugfix",
                        "model": "gemini-neon",
                        "reviewer": "gpt-6.2-sol",
                        "reason": "stale proposal",
                    },
                )
                self.assertEqual((r_prop.status_code, r_prop.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # Stale heartbeat also rejected 409 STALE_LEADER_EPOCH
            hb_stale = client.post(
                "/api/v1/engine/leader/lease/heartbeat",
                headers=hdr_a,
                json={"epoch": 1, "ttl_seconds": 120.0},
            )
            self.assertEqual((hb_stale.status_code, hb_stale.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # 6. Active Leader B succeeds at epoch=2 (create, propose, heartbeat, brief)
            hb_b = client.post(
                "/api/v1/engine/leader/lease/heartbeat",
                headers=hdr_b,
                json={"epoch": 2, "ttl_seconds": 120.0},
            )
            self.assertEqual(hb_b.status_code, 200, hb_b.text)
            prop_b = client.post(
                "/api/v1/engine/team/propose",
                headers={**hdr_b, "X-Leader-Epoch": "2"},
                json={
                    "task_id": tid,
                    "kind": "bugfix",
                    "model": "gpt-6.2-sol",
                    "reviewer": "gemini-hydrogen",
                    "reason": "active leader proposal",
                },
            )
            self.assertEqual(prop_b.status_code, 201, prop_b.text)

            # 7. Owner standby order + battle brief (<1500 tokens) + Owner override always works
            st_ok = client.post(
                "/api/v1/engine/leader/standby-order",
                headers=self._owner_headers(),
                json={"standby_order": ["gemini-neon", "gpt-6.2-sol", "deepseek-v4.1-flash-1214"]},
            )
            self.assertEqual(st_ok.status_code, 200, st_ok.text)
            self.assertEqual(
                st_ok.json()["standby_order"],
                ["gemini-neon", "gpt-6.2-sol", "deepseek-v4.1-flash-1017"],
            )
            # Non-owner cannot change standby order
            st_deny = client.post(
                "/api/v1/engine/leader/standby-order",
                headers=hdr_b,
                json={"standby_order": ["gpt-6.2-sol"]},
            )
            self.assertEqual(st_deny.status_code, 403)

            brief = client.get("/api/v1/engine/leader/brief", headers=hdr_b)
            self.assertEqual(brief.status_code, 200, brief.text)
            bdata = brief.json()
            self.assertFalse(bdata["degraded_scheduler_only"])
            self.assertEqual(bdata["lease"]["epoch"], 2)
            self.assertEqual(bdata["lease"]["handoff_note"], "Gemini low quota; switched shift to Sol")
            self.assertLess(len(json.dumps(bdata, ensure_ascii=False)), 6000)

            # Owner override can still create task even while Leader B holds lease
            owner_task = client.post(
                "/api/v1/engine/tasks",
                headers=self._owner_headers(),
                json={"objective": "Owner override task"},
            )
            self.assertEqual(owner_task.status_code, 201)

            # 8. Voluntary release by Leader B bumps epoch -> 3 and blocks Leader B until re-acquired
            rel_b = client.post(
                "/api/v1/engine/leader/lease/release",
                headers=hdr_b,
                json={"epoch": 2, "handoff_note": "Shift done"},
            )
            self.assertEqual(rel_b.status_code, 200)
            self.assertEqual(rel_b.json()["lease"]["epoch"], 3)
            self.assertFalse(rel_b.json()["lease"]["active"])
            r_after_rel = client.post(
                "/api/v1/engine/tasks",
                headers=hdr_b,
                json={"objective": "After release"},
            )
            self.assertEqual((r_after_rel.status_code, r_after_rel.json()["code"]), (409, "STALE_LEADER_EPOCH"))

    def test_ac09_degraded_scheduler_continuity_after_leader_lease_expiry_and_metrics(self) -> None:
        """AC-09 + P2-3: Leader lease expires -> scheduler STILL verifies & runs auto-QA -> metrics computed."""
        engine = V1ControlEngine(
            self.root / "ac09.sqlite",
            clock=lambda: self.now,
            enable_codex_dispatch=True,
            enable_flagship_models=True,
        )
        self.addCleanup(engine.close)
        engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=3600)

        # Leader acquires a 30s lease and creates a pre-authorized task
        acq = engine.acquire_leader_lease(
            actor="leader",
            holder_binding_id="mcp-leader-1",
            holder_model_id="gemini-neon",
            holder_client_app="antigravity",
            ttl_seconds=30.0,
        )
        self.assertEqual(acq["lease"]["epoch"], 1)

        task = engine.create_task(
            actor="leader",
            objective="AC-09 autonomous continuity",
            repo_ref="demo",
            base_sha=self.base_sha,
            verify_cmd_id="test_val",
            preapproved_reviewer_model="gpt-6.3-astra",
            preapproved_reviewer_effort="high",
            max_auto_reworks=1,
            leader_binding_id="mcp-leader-1",
            leader_epoch=1,
        )
        orch = V1Orchestrator(
            engine=engine,
            worktrees_root=self.root / "wt",
            evidence_root=self.root / "ev",
            repo_paths={"demo": self.repo_path, str(self.repo_path): self.repo_path},
            allowed_commands={"test_val": (sys.executable, "test_val.py")},
        )
        disp = engine.dispatch_attempt(
            actor="leader",
            task_id=task["task_id"],
            dispatch_id="ac09-dev-01",
            model="gpt-6.2-sol",
            effort="medium",
            client_entrypoint="codex_cli_exec",
            leader_binding_id="mcp-leader-1",
            leader_epoch=1,
        )
        dev_att = disp["attempt"]
        wt = orch.prepare_worktree_for_attempt(task=task, attempt=dev_att)
        assert wt is not None

        # NOW ADVANCE CLOCK PAST LEASE EXPIRY (30s -> +60s): Leader is GONE!
        self.now += 60.0
        brief_degraded = engine.get_leader_brief()
        self.assertTrue(brief_degraded["degraded_scheduler_only"])
        self.assertTrue(brief_degraded["lease"]["expired"])

        # Expired leader CANNOT dispatch new tasks
        with self.assertRaises(EngineError) as stale_ctx:
            engine.create_task(
                actor="leader",
                objective="Blocked after expiry",
                leader_binding_id="mcp-leader-1",
                leader_epoch=1,
            )
        self.assertEqual(stale_ctx.exception.code, "STALE_LEADER_EPOCH")

        # Worker finishes and submits -> Scheduler runs autonomously WITHOUT any active leader!
        (Path(wt["worktree_path"]) / "val.py").write_text("X = 2\n", encoding="utf-8")
        engine.record_attempt_param_evidence(
            attempt_id=dev_att["attempt_id"],
            dispatch_id=dev_att["dispatch_id"],
            observed_model="gpt-6.2-sol",
            observed_effort="medium",
            observed_provider="openai",
            evidence_ref="codex-rollout://sol-ac09-dev#line=4",
            source="codex_cli_adapter",
        )
        engine.submit_codex_worktree(
            task_id=task["task_id"],
            attempt_id=dev_att["attempt_id"],
            dispatch_id=dev_att["dispatch_id"],
            report_id="ac09-rep-01",
            submit_fn=lambda: orch.worktree_manager.submit_attempt_worktree(
                repo_path=wt["repo_path"],
                worktree_path=wt["worktree_path"],
                base_sha=wt["base_sha"],
            ),
            payload={"summary": "set X=2"},
            evidence_ref="codex-exit://ac09",
        )

        def fake_astra_qa(cmd, cwd=None, **_kw):
            sha = _git(Path(cwd), "rev-parse", "HEAD")
            verdict = json.dumps({"verdict": "PASS", "checked_sha": sha, "findings": []})
            stdout = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "astra-ac09-qa"}),
                    json.dumps({"type": "turn.started"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"OK\n```json\n{verdict}\n```"}}),
                    json.dumps({"type": "turn.completed"}),
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        codex_adapter = CodexCliAdapter(
            engine=engine,
            state_store=CodexWakeStore(self.root / "codex_ac09.sqlite"),
            codex_exe="codex.cmd",
            sessions_dir=self.root / "codex_sessions",
            runner=fake_astra_qa,
        )
        state = SimpleNamespace(codex_adapter=codex_adapter, deepseek_adapter=None, codex_bg_tasks=set())
        auto_qa, auto_rework = build_scheduler_dispatchers(
            app_state_getter=lambda: state,
            engine=engine,
            orchestrator=orch,
            codex_adapter=codex_adapter,
        )
        sched = PipelineScheduler(
            engine,
            orchestrator=orch,
            auto_qa_dispatcher=auto_qa,
            auto_rework_dispatcher=auto_rework,
            enable_toast=False,
        )
        astra_receipt = {
            "evidence_found": True,
            "thread_id": "astra-ac09-qa",
            "observed_model": "gpt-6.3-astra",
            "observed_effort": "high",
            "observed_provider": "openai",
            "evidence_ref": "codex-rollout://astra-ac09-qa#line=4",
        }

        async def _run():
            with patch("meowteam.v1.codex_adapter.extract_codex_param_evidence", return_value=astra_receipt):
                sched.start(reclaim_on_startup=False)
                try:
                    res = await sched.await_tasks([task["task_id"]], timeout_s=15.0)
                    if state.codex_bg_tasks:
                        await asyncio.gather(*list(state.codex_bg_tasks), return_exceptions=True)
                    return res
                finally:
                    await sched.stop()

        res = asyncio.run(_run())
        self.assertFalse(res["timed_out"], res)
        self.assertEqual(res["tasks"][task["task_id"]]["settled_reason"], "QA_PASSED")

        # Verify brief shows task in ready_for_merge even while leader is offline!
        brief_ready = engine.get_leader_brief()
        self.assertEqual(brief_ready["summary"]["ready_for_merge"], 1)
        self.assertEqual(brief_ready["ready_for_merge"][0]["task_id"], task["task_id"])

        # P2-3: Verify durable post-task metrics
        metrics = engine.get_model_metrics()
        self.assertIn("gpt-6.2-sol", metrics["by_model"])
        self.assertIn("gpt-6.3-astra", metrics["by_model"])
        sol_m = metrics["by_model"]["gpt-6.2-sol"]
        self.assertEqual(sol_m["dev_attempts"], 1)
        self.assertEqual(sol_m["verified_count"], 1)
        self.assertEqual(sol_m["first_pass_rate"], 1.0)
        self.assertEqual(sol_m["rework_rate"], 0.0)
        self.assertEqual(sol_m["silent_failure_rate"], 0.0)
        self.assertIsNotNone(sol_m["avg_duration_seconds"])
        self.assertEqual(metrics["by_model"]["gpt-6.3-astra"]["qa_attempts"], 1)

    def test_mcp_p2_tools_registered_and_callable(self) -> None:
        app = build_hub(
            (),
            state_dir=self.root / "hub_mcp_p2",
            owner_token=OWNER_TOKEN,
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            require_attested_quota=False,
        )
        with TestClient(app, base_url=ORIGIN) as client:
            _bid, tok = self._bind_leader(
                client, client_app="antigravity", model_id="gemini-neon", session_id="mcp-p2-sess"
            )
            class _AsgiHubClient(CockpitHubClient):
                async def request(self, path, *, method="GET", body=None, extra_headers=None, timeout=15.0):
                    headers = {"Authorization": f"Bearer {self.token}", "Origin": self.origin, **(extra_headers or {})}
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url=self.base_url,
                        headers=headers,
                        timeout=timeout,
                    ) as ac:
                        r = await ac.request(method, f"/{path.lstrip('/')}", json=body)
                        return r.json()

            hub_client = _AsgiHubClient(
                client_app="antigravity",
                default_model="gemini-neon",
                session_id="mcp-p2-sess",
                token=tok,
                port=8770,
            )
            mcp = build_v1_mcp(hub_client)

            async def _exercise():
                tools = {t.name for t in await mcp.list_tools()}
                self.assertIn("v1_get_leader_brief", tools)
                self.assertIn("v1_leader_lease", tools)
                self.assertIn("v1_get_metrics", tools)

                def _unwrap(res):
                    if hasattr(res, "structuredContent") and isinstance(res.structuredContent, dict):
                        return res.structuredContent
                    if hasattr(res, "content") and res.content:
                        return json.loads(res.content[0].text)
                    return json.loads(res[0][0].text if isinstance(res, tuple) else res[0].text)

                res_acq = await mcp.call_tool("v1_leader_lease", {"action": "acquire", "ttl_seconds": 120.0})
                acq_payload = _unwrap(res_acq)
                self.assertEqual(acq_payload["lease"]["epoch"], 1)

                res_brief = await mcp.call_tool("v1_get_leader_brief", {})
                brief_payload = _unwrap(res_brief)
                self.assertEqual(brief_payload["lease"]["epoch"], 1)
                self.assertFalse(brief_payload["degraded_scheduler_only"])

                res_met = await mcp.call_tool("v1_get_metrics", {"limit": 100})
                met_payload = _unwrap(res_met)
                self.assertIn("by_model", met_payload)

            asyncio.run(_exercise())

    def test_r2_regression_blockers_b1_b2_b3_b4_b5(self) -> None:
        """Regression tests for all 5 Sol R1 Blockers (B1..B5)."""
        from meowteam.v1.team_plan import get_proposal

        self.now = time.time()
        boot_dir = self.root / "hub_r2_boot"
        app = build_hub(
            (),
            state_dir=self.root / "hub_r2_reg",
            bootstrap_dir=boot_dir,
            owner_token=OWNER_TOKEN,
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            require_attested_quota=False,
            repo_paths={"demo": self.repo_path},
            enable_codex_dispatch=True,
            enable_deepseek_dispatch=True,
        )
        engine = app.state.v1_engine
        engine._clock = lambda: self.now
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=3600)
        engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=3600)

        with TestClient(app, base_url=ORIGIN) as client:
            bid_a, tok_a = self._bind_leader(
                client, client_app="antigravity", model_id="gemini-neon", session_id="r2-leader-a"
            )
            bid_b, tok_b = self._bind_leader(
                client, client_app="chatgpt", model_id="gpt-6.2-sol", session_id="r2-leader-b"
            )
            # Non-leader worker binding for B4 auth check
            r_worker = client.post(
                "/api/v1/cockpit/mcp/bindings",
                headers=self._owner_headers(),
                json={"client_app": "chatgpt", "model_id": "gpt-6.2-sol", "session_id": "r2-worker-1"},
            )
            self.assertEqual(r_worker.status_code, 201, r_worker.text)
            tok_worker = r_worker.json()["mcp_token"]

            hdr_a = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_a}"}
            hdr_b = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_b}"}
            hdr_worker = {"Origin": ORIGIN, "Authorization": f"Bearer {tok_worker}"}
            # Mark Leader A active in cockpit so active_mcp_bindings() recognizes its proposal
            hb_cockpit = client.post(
                "/api/v1/cockpit/mcp/heartbeat",
                headers=hdr_a,
                json={"client_app": "antigravity", "model_id": "gemini-neon", "session_id": "r2-leader-a"},
            )
            self.assertEqual(hb_cockpit.status_code, 200, hb_cockpit.text)

            # Mint a real local browser leader session cookie (role="leader", NOT owner) via OTP exchange for B1
            otp_code = "p2-r2-leader-otp-0001"
            (boot_dir / f"{hashlib.sha256(otp_code.encode('utf-8')).hexdigest()}.json").write_text(
                json.dumps({"role": "leader", "expires_at": time.time() + 120}),
                encoding="utf-8",
            )
            browser_client = TestClient(app, base_url=ORIGIN)
            self.addCleanup(browser_client.close)
            r_exch = browser_client.post("/api/hub/session/exchange", json={"code": otp_code}, headers={"Origin": ORIGIN})
            self.assertEqual(r_exch.status_code, 200, r_exch.text)
            browser_hdr = {"Origin": ORIGIN, "X-CSRF-Token": r_exch.json()["csrf_token"]}

            # Leader A acquires epoch=1 with sensitive text in handoff_note (B4 sanitization check)
            acq_a = client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=hdr_a,
                json={
                    "ttl_seconds": 120.0,
                    "handoff_note": "<think>secret chain</think> key=sk-secret1234567890 Bearer tok99887766 ok",
                },
            )
            self.assertEqual(acq_a.status_code, 200, acq_a.text)
            self.assertEqual(acq_a.json()["lease"]["epoch"], 1)

            # B1: Browser leader cookie CANNOT force takeover, CANNOT release Leader A's lease,
            # and CANNOT create/dispatch tasks while Leader A holds epoch=1!
            b1_force = browser_client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=browser_hdr,
                json={"holder_binding_id": "hijack", "force": True, "ttl_seconds": 120.0},
            )
            self.assertEqual(b1_force.status_code, 403, b1_force.text)

            b1_rel = browser_client.post(
                "/api/v1/engine/leader/lease/release",
                headers=browser_hdr,
                json={"holder_binding_id": bid_a, "epoch": 1},
            )
            self.assertEqual(b1_rel.status_code, 403, b1_rel.text)

            b1_create = browser_client.post(
                "/api/v1/engine/tasks",
                headers=browser_hdr,
                json={"objective": "Browser leader bypass attempt"},
            )
            self.assertEqual((b1_create.status_code, b1_create.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # B3: Active Leader A omitting X-Leader-Epoch is rejected once epoch >= 1!
            b3_omit = client.post(
                "/api/v1/engine/tasks",
                headers=hdr_a,
                json={"objective": "Omitted epoch header"},
            )
            self.assertEqual((b3_omit.status_code, b3_omit.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # Leader A creates task and records team proposal at epoch=1
            t_res = client.post(
                "/api/v1/engine/tasks",
                headers={**hdr_a, "X-Leader-Epoch": "1"},
                json={"objective": "B2 proposal task", "repo_ref": "demo", "base_sha": self.base_sha},
            )
            self.assertEqual(t_res.status_code, 201, t_res.text)
            tid = t_res.json()["task_id"]

            p1 = client.post(
                "/api/v1/engine/team/propose",
                headers={**hdr_a, "X-Leader-Epoch": "1"},
                json={
                    "task_id": tid,
                    "kind": "bugfix",
                    "model": "gpt-6.2-sol",
                    "reviewer": "gemini-hydrogen",
                    "reason": "Epoch 1 proposal",
                },
            )
            self.assertEqual(p1.status_code, 201, p1.text)
            self.assertEqual(p1.json()["leader_epoch"], 1)
            self.assertIsNotNone(get_proposal(app, engine, engine.get_task(tid)))

            # B3: Voluntary release without epoch is rejected with 409 STALE_LEADER_EPOCH
            rel_no_ep = client.post(
                "/api/v1/engine/leader/lease/release",
                headers=hdr_a,
                json={"handoff_note": "missing epoch"},
            )
            self.assertEqual((rel_no_ep.status_code, rel_no_ep.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # B2: Owner forces handover to Leader B -> epoch=2; old epoch=1 proposal MUST be invalidated!
            to_b = client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=self._owner_headers(),
                json={
                    "holder_binding_id": bid_b,
                    "holder_model_id": "gpt-6.2-sol",
                    "holder_client_app": "chatgpt",
                    "holder_session_id": "r2-leader-b",
                    "ttl_seconds": 120.0,
                    "force": True,
                },
            )
            self.assertEqual(to_b.status_code, 200)
            self.assertEqual(to_b.json()["lease"]["epoch"], 2)
            self.assertIsNone(get_proposal(app, engine, engine.get_task(tid)))

            # B3: Leader A re-acquires after Owner releases (epoch=3 -> epoch=4): old epoch=1 & omitted header STILL rejected!
            client.post("/api/v1/engine/leader/lease/release", headers=self._owner_headers(), json={})
            reacq_a = client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=hdr_a,
                json={"ttl_seconds": 120.0},
            )
            self.assertEqual(reacq_a.status_code, 200)
            self.assertEqual(reacq_a.json()["lease"]["epoch"], 4)
            for bad_hdr in ({}, {"X-Leader-Epoch": "1"}):
                r_bad = client.post(
                    "/api/v1/engine/tasks",
                    headers={**hdr_a, **bad_hdr},
                    json={"objective": "Stale or missing epoch after re-acquire"},
                )
                self.assertEqual((r_bad.status_code, r_bad.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # B4: Non-leader worker binding gets 403 on /api/v1/engine/leader/brief
            brief_worker = client.get("/api/v1/engine/leader/brief", headers=hdr_worker)
            self.assertEqual(brief_worker.status_code, 403, brief_worker.text)

            # B4: Secret/thinking redaction + exact COUNT(*) summary + hard <= 4500 char cap under 28 open tasks
            # AND minimized public lease (no raw holder_binding_id / holder_session_id)
            for i in range(28):
                engine.create_task(
                    actor="owner",
                    objective=f"Heavy task #{i} with secret sk-leaksecret999999 and <think>hidden</think> " + ("x" * 60),
                )
            engine.enqueue_pipeline_event(
                task_id=tid,
                attempt_id=None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key="b4-esc-secret",
                payload={"code": "TEST_ESC", "stage": "qa", "reason": "Bearer supersecrettoken123 <thought>raw</thought>"},
            )
            brief_ok = client.get("/api/v1/engine/leader/brief", headers=hdr_a)
            self.assertEqual(brief_ok.status_code, 200, brief_ok.text)
            bjson = brief_ok.json()
            btext = json.dumps(bjson, ensure_ascii=False)
            self.assertNotIn("holder_binding_id", bjson["lease"])
            self.assertNotIn("holder_session_id", bjson["lease"])
            self.assertGreaterEqual(bjson["summary"]["open_or_active_tasks"], 29)
            self.assertLessEqual(len(btext), 4500)
            self.assertNotIn("sk-secret1234567890", btext)
            self.assertNotIn("sk-leaksecret999999", btext)
            self.assertNotIn("tok99887766", btext)
            self.assertNotIn("supersecrettoken123", btext)
            self.assertNotIn("secret chain", btext)
            self.assertNotIn("<think>", btext)
            self.assertNotIn("<thought>", btext)

            # Sol R2 residual 1 & 2: handoff_resume rejects browser leader without lease,
            # AND natural lease expiry immediately invalidates team.proposed; browser session can acquire when vacant + pass X-Leader-Epoch!
            r_ho_block = browser_client.post(
                "/api/v1/engine/handoffs/nonexistent-ho/resume",
                headers={**browser_hdr, "Idempotency-Key": "r2-ho-block-01"},
                json={"confirmed_repo_sha": self.base_sha, "model": "gpt-6.2-sol"},
            )
            self.assertEqual((r_ho_block.status_code, r_ho_block.json()["code"]), (409, "STALE_LEADER_EPOCH"))

            # Leader A proposes at epoch=4, then clock advances past 120s TTL -> proposal MUST be invalidated!
            p4 = client.post(
                "/api/v1/engine/team/propose",
                headers={**hdr_a, "X-Leader-Epoch": "4"},
                json={
                    "task_id": tid,
                    "kind": "bugfix",
                    "model": "gpt-6.2-sol",
                    "reviewer": "gemini-hydrogen",
                    "reason": "Epoch 4 before natural expiry",
                },
            )
            self.assertEqual(p4.status_code, 201, p4.text)
            self.assertIsNotNone(get_proposal(app, engine, engine.get_task(tid)))
            self.now += 200.0
            self.assertIsNone(get_proposal(app, engine, engine.get_task(tid)))

            # Browser session acquires now-expired lease -> epoch=5 -> succeeds creating task with X-Leader-Epoch: 5!
            web_acq = browser_client.post(
                "/api/v1/engine/leader/lease/acquire",
                headers=browser_hdr,
                json={"ttl_seconds": 120.0},
            )
            self.assertEqual(web_acq.status_code, 200, web_acq.text)
            self.assertEqual(web_acq.json()["lease"]["epoch"], 5)
            web_task = browser_client.post(
                "/api/v1/engine/tasks",
                headers={**browser_hdr, "X-Leader-Epoch": "5"},
                json={"objective": "Browser holder valid epoch task"},
            )
            self.assertEqual(web_task.status_code, 201, web_task.text)

            # Verify workbench.js sends X-Leader-Epoch
            wb_js = client.get("/workbench.js").text
            self.assertIn("X-Leader-Epoch", wb_js)

        # B5: Metrics accuracy: MOST RECENT window, cross-effort rework attribution (rework_rate <= 1.0),
        # and silent_failures excludes explicit client.failed + RECONCILING!
        m_engine = V1ControlEngine(
            self.root / "b5_metrics.sqlite",
            clock=lambda: self.now,
            enable_codex_dispatch=True,
        )
        self.addCleanup(m_engine.close)
        m_engine.set_pool_state(pool_id="work_codex", availability="AVAILABLE", max_slots=1, ttl_seconds=3600)

        # Task 1 (oldest): fails with EXPLICIT client.failed at medium -> NOT a silent failure;
        # then reworks at high -> VERIFIED! Rework must attribute to initial effort ('medium'), NOT 'high'!
        t1 = m_engine.create_task(actor="owner", objective="B5 task 1 cross-effort rework")
        a1 = m_engine.dispatch_attempt(
            actor="owner", task_id=t1["task_id"], dispatch_id="b5-t1-a1", model="gpt-6.2-sol", effort="medium",
            client_entrypoint="codex_cli_exec",
        )["attempt"]
        self.now += 5.0
        m_engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=a1["attempt_id"],
            dispatch_id=a1["dispatch_id"],
            report_id="b5-rep-fail",
            event_type="FAILED",
            payload={"reason": "explicit unit test error"},
            source="codex_cli_adapter",
        )
        self.now += 5.0
        a2 = m_engine.dispatch_attempt(
            actor="owner", task_id=t1["task_id"], dispatch_id="b5-t1-a2", model="gpt-6.2-sol", effort="high",
            client_entrypoint="codex_cli_exec",
        )["attempt"]
        self.now += 5.0
        m_engine.record_attempt_param_evidence(
            attempt_id=a2["attempt_id"],
            dispatch_id=a2["dispatch_id"],
            observed_model="gpt-6.2-sol",
            observed_effort="high",
            observed_provider="openai",
            evidence_ref="codex://b5-a2",
            source="codex_cli_adapter",
        )
        m_engine.receive_client_report(
            task_id=t1["task_id"],
            attempt_id=a2["attempt_id"],
            dispatch_id=a2["dispatch_id"],
            report_id="b5-rep-sub",
            event_type="SUBMITTED",
            commit_sha="a" * 40,
            payload={"summary": "fixed"},
            source="codex_cli_adapter",
        )
        m_engine.record_verification(
            actor="verifier",
            task_id=t1["task_id"],
            attempt_id=a2["attempt_id"],
            commit_sha="a" * 40,
            verify_cmd_id="pytest",
            exit_code=0,
            evidence_ref="ev://ok",
        )

        # Task 2 (middle): silent failure (infra fail_attempt without client.failed/client.submitted)
        self.now += 5.0
        t2 = m_engine.create_task(actor="owner", objective="B5 task 2 silent failure")
        a3 = m_engine.dispatch_attempt(
            actor="owner", task_id=t2["task_id"], dispatch_id="b5-t2-a1", model="gpt-6.2-sol", effort="medium",
            client_entrypoint="codex_cli_exec",
        )["attempt"]
        self.now += 5.0
        m_engine.fail_attempt(
            attempt_id=a3["attempt_id"], dispatch_id=a3["dispatch_id"], reason="process vanished", source="orchestrator"
        )

        # Task 3 (most recent): stuck in RECONCILING (NOT counted as silent_failure!)
        self.now += 5.0
        t3 = m_engine.create_task(actor="owner", objective="B5 task 3 reconciling")
        a4 = m_engine.dispatch_attempt(
            actor="owner", task_id=t3["task_id"], dispatch_id="b5-t3-a1", model="gpt-6.2-sol", effort="medium",
            client_entrypoint="codex_cli_exec",
        )["attempt"]
        self.now += 5.0
        m_engine.hold_uncertain_dispatch(
            attempt_id=a4["attempt_id"], dispatch_id=a4["dispatch_id"], source="codex_cli_adapter"
        )

        full_m = m_engine.get_model_metrics(limit_attempts=50)
        self.assertEqual(full_m["window"], "most_recent")
        sol = full_m["by_model"]["gpt-6.2-sol"]
        self.assertEqual(sol["dev_attempts"], 4)
        self.assertEqual(sol["reconciling_count"], 1)
        # Only a3 (1/4 = 0.25) is a silent failure; a1 had explicit client.failed and a4 is still RECONCILING
        self.assertEqual(sol["silent_failure_rate"], 0.25)
        self.assertLessEqual(sol["rework_rate"], 1.0)
        by_eff = {(r["model_id"], r["effort"]): r for r in full_m["by_model_effort"]}
        # Rework from a1(medium) -> a2(high) attributed to 'medium' (1/3 = 0.3333), NOT 'high'!
        self.assertLessEqual(by_eff[("gpt-6.2-sol", "medium")]["rework_rate"], 1.0)
        self.assertEqual(by_eff[("gpt-6.2-sol", "medium")]["rework_rate"], 0.3333)
        self.assertIsNone(by_eff[("gpt-6.2-sol", "high")]["rework_rate"])

        # Limit=2 MUST return the 2 MOST RECENT attempts (a3 FAILED + a4 RECONCILING), NOT oldest (a1 + a2 VERIFIED)!
        recent_m = m_engine.get_model_metrics(limit_attempts=2)
        self.assertEqual(recent_m["sample_attempts"], 2)
        recent_sol = recent_m["by_model"]["gpt-6.2-sol"]
        self.assertEqual(recent_sol["verified_count"], 0)
        self.assertEqual(recent_sol["failed_count"], 1)
        self.assertEqual(recent_sol["reconciling_count"], 1)
        self.assertEqual(recent_sol["silent_failure_rate"], 0.5)

        # Window boundary guard (limit=3 excludes a1 so rework a2(high) is at start of window):
        # a2 MUST NOT be miscounted as a first_pass_task for 'high'!
        boundary_m = m_engine.get_model_metrics(limit_attempts=3)
        boundary_by_eff = {(r["model_id"], r["effort"]): r for r in boundary_m["by_model_effort"]}
        self.assertEqual(boundary_by_eff[("gpt-6.2-sol", "high")]["verified_count"], 1)
        self.assertIsNone(boundary_by_eff[("gpt-6.2-sol", "high")]["first_pass_rate"])


if __name__ == "__main__":
    unittest.main()
