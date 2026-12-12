from pathlib import Path
from dataclasses import replace
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from meowteam.v1.engine import V1ControlEngine
from meowteam.v1.team_plan import PlanInput, evidence, plan, runtime_blocks


class TeamPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine = V1ControlEngine(Path(tmp.name) / "team.sqlite")
        self.addCleanup(self.engine.close)
        self.task = self.engine.create_task(actor="leader", objective="Check team plan",
                                            repo_ref="sample", base_sha="c"*40, verify_cmd_id="test_resource_filters")

    def preview(self, **options):
        req = PlanInput(task_id=self.task["task_id"], kind="regression_test", **options)
        return plan(self.engine, self.task, req)

    def test_preview_only_when_unknown_expired_or_full(self):
        for params in ({}, {"ttl_seconds": -1}, {"max_slots": 0}):
            if params:
                self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", **params)
            result = self.preview()
            self.assertEqual(result["model"], "gemini-neon")
            self.assertTrue(result["blockers"])
        self.assertFalse(self.engine.list_attempts())

    def test_distinct_qa_and_leader_binding_required(self):
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        self.assertFalse(self.preview()["blockers"])
        for mid in ("gemini-hydrogen", "claude-sonnet-5.5", "not-a-model"):
            self.assertTrue(self.preview(mode="manual", model=mid, reviewer="gemini-hydrogen")["blockers"])
        self.assertTrue(self.preview(mode="leader", model="gemini-neon")["blockers"])

    def test_benchmark_versions_and_sample_floor(self):
        self.assertEqual(evidence("deepseek-v4.1-flash-1017")["version"], "4.0")
        self.assertEqual(evidence("gemini-neon")["version"], "4.1")
        self.assertIsNone(evidence("unverified"))
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        with patch("meowteam.v1.team_plan.local_history", return_value={"gemini-neon": (4, 4)}) as history:
            self.assertFalse(self.preview()["reason"].startswith("同仓库"))
            history.return_value = {"gemini-neon": (4, 5)}
            self.assertTrue(self.preview()["reason"].startswith("同仓库"))

    def test_real_sender_unavailable_even_with_slots(self):
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        bridge = SimpleNamespace(bridge_url="http://127.0.0.1:8766", bridge_leader_token="fixture",
                                 transport=None, resolve_repo_path=lambda ref: "sample")
        self.assertTrue(runtime_blocks(self.engine, self.task, bridge, self.preview()))
        self.assertFalse(self.engine.list_attempts())

    def test_weighted_leader_and_pair_switch_on_shared_pool_exhaustion(self):
        reg = self.engine.profiles
        # Only this isolated registry has a second executor and QA channel.
        for mid, template in (("backup-dev", "gemini-neon"), ("backup-qa", "gemini-hydrogen")):
            reg._profiles[mid] = replace(reg.get(template), model_id=mid, pool="reserve")
            reg.active_route_models += (mid,)
        reg.qa_route_models += ("backup-qa",)
        self.engine.set_pool_state(pool_id="reserve", availability="AVAILABLE")
        req = PlanInput(task_id=self.task["task_id"], mode="weighted", weights={
            "gemini-neon": dict(leader=100, execute=100, qa=0),
            "gemini-hydrogen": dict(leader=99, execute=0, qa=90)})
        leaders = {"gemini-neon", "gemini-hydrogen", "backup-dev"}
        with patch("meowteam.v1.team_plan.local_history", side_effect=AssertionError):
            for state in ("AVAILABLE", "EXHAUSTED", "UNKNOWN", "LOW", "AVAILABLE"):
                self.engine.set_pool_state(pool_id="gemini", availability=state)
                result = plan(self.engine, self.task, req, leaders=leaders)
                expected = (("gemini-neon", "gemini-neon", "gemini-hydrogen") if state == "AVAILABLE"
                            else ("backup-dev", "backup-dev", "backup-qa"))
                self.assertEqual((result["roster"]["leader"], result["model"], result["reviewer"]), expected)
                self.assertFalse(result["blockers"])
        self.engine.set_pool_state(pool_id="gemini", availability="EXHAUSTED")
        verified = dict(self.task, status="VERIFIED", verified_attempt_id="original", verified_commit_sha="a"*40)
        with patch.object(self.engine, "get_attempt", return_value={"model_id": "gemini-neon"}):
            result = plan(self.engine, verified, req, leaders=leaders)
            self.assertEqual((result["model"], result["reviewer"]), ("gemini-neon", "backup-qa"))
            self.assertFalse(result["blockers"])

    def test_weight_zero_never_falls_back_to_self_review(self):
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        for mid in ("gemini-neon", "gemini-hydrogen"):
            result = self.preview(mode="weighted", weights={mid: dict(leader=0, execute=0, qa=0)})
            self.assertTrue(result["blockers"])
            self.assertFalse(result["model"])
            self.assertFalse(result["roster"]["leader"])
        for weight in (-1, 101, True):
            with self.assertRaises(ValueError):
                self.preview(mode="weighted", weights={"gemini-neon": dict(leader=weight, execute=50, qa=50)})

    def test_deepseek_uses_its_own_runtime_not_antigravity(self):
        bridge = SimpleNamespace(resolve_repo_path=lambda ref: "sample", bridge_url=None)
        result = dict(stage="execute", model="deepseek-v4.1-flash-1017")
        adapter = SimpleNamespace(wake_blockers=lambda: ["ACCOUNT_UNVERIFIED"])
        blocked = runtime_blocks(self.engine, self.task, bridge, result, adapter)
        self.assertEqual(blocked, ["执行账户未与查询钱包核验"])
        self.assertTrue(runtime_blocks(self.engine, self.task, bridge, result))
        adapter.wake_blockers = lambda: []
        self.assertFalse(runtime_blocks(self.engine, self.task, bridge, result, adapter))
