from pathlib import Path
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
