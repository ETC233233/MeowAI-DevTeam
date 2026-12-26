"""Deterministic isolated tests for 8770 DeepSeek normal dispatch wiring."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from meowteam.budget import BudgetGate
from meowteam.private_directory import protect_directory
from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.deepseek_adapter import DeepSeekHarnessAdapter, DeepSeekWakeStore
from meowteam.v1.engine import V1ControlEngine
from meowteam.v1.quota_collector import collect_and_write_deepseek_observation

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "v1-8770-deepseek-dispatch-owner-" + "d" * 24
COLLECTOR_SECRET = b"v1-8770-deepseek-collector-secret-0123456789"


class V18770DeepSeekDispatchTests(unittest.TestCase):
    def _setup_hub(
        self,
        *,
        enable_deepseek_dispatch: bool = True,
        budget_config: dict | None = None,
        seed_incomplete_launch: bool = False,
        runner_failure=None,
        default_runner: bool = False,
    ):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()  # Windows TEMP may use an 8.3 alias; admit the canonical directory.
        state = root / "hub"
        boot = root / "boot"
        protect_directory(state)
        obs_path = state / "quota-observations.json"
        v1_db = state / "meowai_v1.sqlite3"
        sessions_dir = root / "dsh-sessions"
        (sessions_dir / "ws-test").mkdir(parents=True)
        work_dir = root / "authorized-ws"
        work_dir.mkdir(parents=True)

        neon = build_app(root / "n", Config(mode="bridge"), port=8766)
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

        runner_calls: list[dict] = []

        def fake_runner(cmd, **kwargs):
            runner_calls.append({"cmd": list(cmd), "cwd": kwargs.get("cwd")})
            if runner_failure is not None:
                raise runner_failure
            out = json.dumps({"event": "completed", "sessionId": "dsh-sess-001"}) + "\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        adapter_engine = V1ControlEngine(
            v1_db,
            quota_observations_path=obs_path,
            collector_secret=COLLECTOR_SECRET,
            enable_deepseek_dispatch=enable_deepseek_dispatch,
        )
        self.addCleanup(adapter_engine.close)
        adapter_gate = BudgetGate(
            state / "budget.sqlite3",
            obs_path,
            config=budget_config,
            collector_secret=COLLECTOR_SECRET,
        )
        self.addCleanup(adapter_gate.close)
        wake_store = DeepSeekWakeStore(state / "deepseek_wake.sqlite3")

        if seed_incomplete_launch:
            t = adapter_engine.create_task(actor="owner", objective="Restart reconcile task")
            now_iso = adapter_engine._now_iso()
            with adapter_engine._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO attempts(
                        attempt_id, task_id, session_id, dispatch_id, request_hash,
                        pool_id, model_id, effort, status, cancel_requested,
                        workspace_path, lease_expires_at, infra_heartbeat_at,
                        client_entrypoint, created_at, updated_at
                    ) VALUES ('att-boot-1', ?, NULL, 'disp-boot-1', 'h-boot', 'deepseek',
                              'deepseek-v4.1-flash-1017', 'low', 'RUNNING', 0, ?, ?, ?,
                              'deepseek_harness_headless', ?, ?)
                    """,
                    (
                        t["task_id"],
                        str(work_dir),
                        adapter_engine._now() + 600,
                        adapter_engine._now(),
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET active_attempt_id='att-boot-1', updated_at=? WHERE task_id=?",
                    (now_iso, t["task_id"]),
                )
            wake_store.reserve(
                task_id=t["task_id"],
                attempt_id="att-boot-1",
                dispatch_id="disp-boot-1",
                entrypoint="deepseek_harness_headless",
                requested_model="deepseek-v4.1-flash-1017",
                requested_effort="low",
            )

        adapter = DeepSeekHarnessAdapter(
            engine=adapter_engine,
            state_store=wake_store,
            budget_gate=adapter_gate,
            dsh_bin="dsh.cmd",
            sessions_dir=sessions_dir,
            runner=None if default_runner else fake_runner,
        )

        hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": neon.state.tokens["leader"]},
            state_dir=state,
            bootstrap_dir=boot,
            require_default_leader=False,
            collector_secret=COLLECTOR_SECRET,
            v1_db_path=v1_db,
            v1_quota_observations_path=obs_path,
            owner_token=OWNER_TOKEN,
            deepseek_adapter=adapter,
            enable_deepseek_dispatch=enable_deepseek_dispatch,
        )

        hub = TestClient(hub_app, base_url=ORIGIN)
        hub.__enter__()
        self.addCleanup(hub.__exit__, None, None, None)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

        return root, work_dir, obs_path, hub_app, hub, runner_calls

    @staticmethod
    def _owner_headers(idem: str | None = None) -> dict[str, str]:
        h = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        if idem:
            h["Idempotency-Key"] = idem
        return h

    @staticmethod
    def _seed_deepseek_cny(
        obs_path: Path,
        balance: str = "50.00",
        *,
        checked_at: datetime | None = None,
        ttl: float = 300.0,
    ) -> None:
        collect_and_write_deepseek_observation(
            obs_path,
            api_key="sk-test-fixture-0001",
            secret=COLLECTOR_SECRET,
            ttl_seconds=ttl,
            checked_at=checked_at or datetime.now(timezone.utc),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": balance}],
            },
        )

    def test_default_harness_is_closed_even_with_funded_wallet(self) -> None:
        _root, work, obs, app, hub, _calls = self._setup_hub(default_runner=True)
        self._seed_deepseek_cny(obs, "50.00")
        task = hub.post("/api/v1/engine/tasks", json={"objective": "Default transport exercise"},
                        headers=self._owner_headers()).json()
        response = hub.post("/api/v1/engine/dispatch",
                            json={"task_id": task["task_id"], "model": "deepseek", "workspace_path": str(work)},
                            headers=self._owner_headers("dsh-closed-01"))
        self.assertEqual((response.status_code, response.json().get("code")), (403, "EXECUTION_ADMISSION_REQUIRED"))
        self.assertEqual(app.state.gate.list_active_reservations(), [])

    def test_uncertain_send_preserves_original_attempt_and_budget(self) -> None:
        _root, work, obs, app, hub, calls = self._setup_hub(
            runner_failure=subprocess.TimeoutExpired("fixture-runner", 1),
        )
        self._seed_deepseek_cny(obs, "50.00")
        task = hub.post("/api/v1/engine/tasks", json={"objective": "Uncertain transport exercise"},
                        headers=self._owner_headers()).json()
        body = {"task_id": task["task_id"], "model": "deepseek", "workspace_path": str(work)}
        def dispatch(key, **extra):
            return hub.post("/api/v1/engine/dispatch", json={**body, **extra}, headers=self._owner_headers(key))

        first = dispatch("dsh-uncertain-01")
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["attempt"]["status"], "RECONCILING")
        hold = app.state.gate.list_active_reservations()
        self.assertEqual([row["execution_id"] for row in hold], ["dsh-uncertain-01"])
        self.assertEqual(dispatch("dsh-uncertain-01").status_code, 200)
        self.assertEqual(dispatch("dsh-uncertain-02", conversation_id="different-session").status_code, 409)
        self.assertEqual(app.state.gate.list_active_reservations(), hold)
        self.assertEqual(len(calls), 1)

    def test_default_toggle_disabled_blocks_stage1_route_zero_launches(self) -> None:
        _root, work_dir, obs_path, _hub_app, hub, runner_calls = self._setup_hub(enable_deepseek_dispatch=False)
        self._seed_deepseek_cny(obs_path, "50.00")

        task_id = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Default disabled stage1 route check"},
            headers=self._owner_headers(),
        ).json()["task_id"]

        res = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": task_id, "model": "deepseek", "workspace_path": str(work_dir)},
            headers=self._owner_headers("dsh-disabled-001"),
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertEqual(res.json()["code"], "ROUTE_NOT_ENABLED_IN_STAGE_1")
        self.assertEqual(len(runner_calls), 0)

    def test_repository_task_rejects_caller_selected_workspace_before_launch(self):
        _root, work, obs, app, hub, calls = self._setup_hub()
        self._seed_deepseek_cny(obs)
        task = hub.post("/api/v1/engine/tasks", headers=self._owner_headers(),
                        json={"objective": "Isolated", "repo_ref": "fixture-repo", "base_sha": "abc1234"}).json()
        rejected = hub.post("/api/v1/engine/dispatch", headers=self._owner_headers("dsh-unbound-wt"),
                            json={"task_id": task["task_id"], "model": "deepseek", "workspace_path": str(work)})
        self.assertEqual(rejected.status_code, 403)
        self.assertFalse(calls)
        self.assertEqual(app.state.v1_engine.list_attempts(task_id=task["task_id"]), [])
        self.assertEqual(app.state.gate.list_active_reservations(), [])

    @patch("meowteam.v1.deepseek_adapter.extract_deepseek_param_evidence", return_value={
        "evidence_found": True, "session_id": "dsh-sess-001", "observed_provider": "deepseek-account",
        "observed_model": "deepseek-flash", "observed_effort": "low", "observed_cost_cny": 0.05,
        "evidence_ref": "fixture",
    })
    def test_enabled_dispatch_launches_once_idempotent_retry_and_no_fake_commit_sha(self, _receipt) -> None:
        _root, work_dir, obs_path, hub_app, hub, runner_calls = self._setup_hub(enable_deepseek_dispatch=True)
        self._seed_deepseek_cny(obs_path, "50.00")

        # Include base_sha="abc1234" to prove it is NEVER recycled as a fake SUBMITTED commit_sha!
        task_res = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Run deterministic DeepSeek check", "base_sha": "abc1234"},
            headers=self._owner_headers(),
        )
        self.assertEqual(task_res.status_code, 201, task_res.text)
        task_id = task_res.json()["task_id"]

        # 1. Both gates pass + explicit workspace -> launches once, attributes PROGRESS (no commit) to same attempt_id
        d1 = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": task_id, "model": "deepseek", "workspace_path": str(work_dir)},
            headers=self._owner_headers("dsh-live-001"),
        )
        self.assertEqual(d1.status_code, 201, d1.text)
        body1 = d1.json()
        self.assertEqual(body1["outcome"], "ACCEPTED")
        self.assertEqual(len(runner_calls), 1)
        self.assertEqual(runner_calls[0]["cwd"], str(work_dir))

        att_id = body1["attempt"]["attempt_id"]
        self.assertEqual(body1["deepseek_dispatch"]["attempt_id"], att_id)
        self.assertEqual(body1["deepseek_dispatch"]["outcome"], "COMPLETED")
        self.assertEqual(body1["report"]["outcome"], "RECORDED")
        self.assertEqual(body1["report"]["attempt"]["attempt_id"], att_id)

        # No delivered commit -> MUST record PROGRESS (NOT SUBMITTED), NEVER populate "0000000" or "abc1234",
        # and cleanly release the concurrency slot for completed read-only execution!
        self.assertNotEqual(body1["attempt"]["status"], "SUBMITTED")
        self.assertEqual(body1["attempt"]["status"], "CANCELLED")
        self.assertEqual(body1["attempt"].get("failure_reason"), "readonly_completed_slot_released")
        self.assertFalse(body1["attempt"].get("commit_sha"))
        self.assertEqual(hub_app.state.v1_engine.get_pool_state("deepseek")["in_use_slots"], 0)

        events = hub_app.state.v1_engine.list_events(task_id=task_id)
        ev_by_type = {e["event_type"]: e for e in events}
        for required_ev in (
            "attempt.dispatched",
            "attempt.params_verified",
            "attempt.stop_confirmed",
            "client.progress",
            "attempt.readonly_completed",
        ):
            self.assertIn(required_ev, ev_by_type, f"missing {required_ev} in {list(ev_by_type)}")
            self.assertEqual(ev_by_type[required_ev]["attempt_id"], att_id)
        self.assertNotIn("client.submitted", ev_by_type)
        self.assertNotIn("verification.recorded", ev_by_type)

        # 2. Retry with same Idempotency-Key -> ALREADY_ACCEPTED and launches ONLY ONCE
        d2 = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": task_id, "model": "deepseek", "workspace_path": str(work_dir)},
            headers=self._owner_headers("dsh-live-001"),
        )
        self.assertEqual(d2.status_code, 200, d2.text)
        self.assertEqual(d2.json()["outcome"], "ALREADY_ACCEPTED")
        self.assertEqual(d2.json()["attempt"]["attempt_id"], att_id)
        self.assertEqual(len(runner_calls), 1)

    def test_missing_workspace_returns_422_zero_launches_and_releases_slot(self) -> None:
        _root, _work_dir, obs_path, hub_app, hub, runner_calls = self._setup_hub(enable_deepseek_dispatch=True)
        self._seed_deepseek_cny(obs_path, "50.00")

        task_id = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Missing workspace task"},
            headers=self._owner_headers(),
        ).json()["task_id"]

        res = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": task_id, "model": "deepseek"},
            headers=self._owner_headers("dsh-no-ws-001"),
        )
        self.assertEqual(res.status_code, 422, res.text)
        body = res.json()
        self.assertEqual(body["code"], "WORKSPACE_REQUIRED")
        self.assertEqual(body["attempt"]["status"], "FAILED")
        self.assertEqual(len(runner_calls), 0)
        self.assertEqual(hub_app.state.v1_engine.get_pool_state("deepseek")["in_use_slots"], 0)

    def test_unknown_and_expired_quota_zero_launches(self) -> None:
        _root, work_dir, obs_path, _hub_app, hub, runner_calls = self._setup_hub(enable_deepseek_dispatch=True)

        t_unk = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Unknown quota task"},
            headers=self._owner_headers(),
        ).json()["task_id"]
        r_unk = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": t_unk, "model": "deepseek", "workspace_path": str(work_dir)},
            headers=self._owner_headers("dsh-unk-001"),
        )
        self.assertEqual(r_unk.status_code, 403, r_unk.text)
        self.assertEqual(r_unk.json()["code"], "QUOTA_UNKNOWN")
        self.assertEqual(len(runner_calls), 0)

        old_dt = datetime.now(timezone.utc) - timedelta(seconds=600)
        self._seed_deepseek_cny(obs_path, "50.00", checked_at=old_dt, ttl=60.0)
        t_exp = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Expired quota task"},
            headers=self._owner_headers(),
        ).json()["task_id"]
        r_exp = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": t_exp, "model": "deepseek", "workspace_path": str(work_dir)},
            headers=self._owner_headers("dsh-exp-001"),
        )
        self.assertEqual(r_exp.status_code, 403, r_exp.text)
        self.assertEqual(r_exp.json()["code"], "QUOTA_EXPIRED")
        self.assertEqual(len(runner_calls), 0)

    def test_layer1_passes_layer2_budget_gate_denies_zero_launches_and_releases_slot(self) -> None:
        _root, work_dir, obs_path, hub_app, hub, runner_calls = self._setup_hub(
            enable_deepseek_dispatch=True,
            budget_config={"daily_cap": {"deepseek": 0.01}},
        )
        self._seed_deepseek_cny(obs_path, "50.00")

        task_id = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Layer 2 BudgetGate denial"},
            headers=self._owner_headers(),
        ).json()["task_id"]

        res = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": task_id, "model": "deepseek", "workspace_path": str(work_dir)},
            headers=self._owner_headers("dsh-l2-deny-01"),
        )
        self.assertEqual(res.status_code, 409, res.text)
        body = res.json()
        self.assertEqual(body["code"], "BUDGET_GLOBAL")
        self.assertEqual(body["attempt"]["status"], "FAILED")
        self.assertEqual(len(runner_calls), 0)
        self.assertEqual(hub_app.state.v1_engine.get_pool_state("deepseek")["in_use_slots"], 0)

    def test_arbitrary_bearer_token_rejected_zero_launches_and_startup_reconciles(self) -> None:
        _root, work_dir, obs_path, hub_app, hub, runner_calls = self._setup_hub(
            enable_deepseek_dispatch=True,
            seed_incomplete_launch=True,
        )
        self._seed_deepseek_cny(obs_path, "50.00")

        boot_att = hub_app.state.v1_engine.get_attempt("att-boot-1")
        self.assertEqual(boot_att["status"], "RECONCILING")
        self.assertEqual(len(runner_calls), 0)

        task_id = hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Auth rejection test"},
            headers=self._owner_headers(),
        ).json()["task_id"]

        bad = hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": task_id, "model": "deepseek", "workspace_path": str(work_dir)},
            headers={
                "Origin": ORIGIN,
                "Authorization": "Bearer fake-untrusted-token",
                "Idempotency-Key": "dsh-bad-auth-01",
            },
        )
        self.assertEqual(bad.status_code, 403, bad.text)
        self.assertEqual(len(runner_calls), 0)


if __name__ == "__main__":
    unittest.main()
