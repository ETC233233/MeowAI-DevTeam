"""Member opt-in, quota, stop, concurrency and replay checks for pull-only repo scans."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import patch

from loopback_hub import isolated_hub
from test_v1_stdio import register

ENGINE = "/api/v1/engine"
ASSIGN = ENGINE + "/mcp/assignments"
TARGETS = ENGINE + "/mcp/readonly-members"
REPORT = ENGINE + "/mcp/reports"
MODEL = "gemini-hydrogen"


class PullReadonlyTests(unittest.TestCase):
    def setUp(self):
        self.app, self.client, owner = self.enterContext(isolated_hub())
        self.engine = self.app.state.v1_engine
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=4)
        self.owner = {"Authorization": f"Bearer {owner}"}
        binding = register(self.client, owner, "inspector", "implementer", model=MODEL, permissions=["mcp:readonly"])
        self.worker = {"Authorization": f"Bearer {binding['mcp_token']}"}
        self.binding_id = binding["binding_id"]
        self.task = self.engine.create_task(actor="owner", objective="只读检查", lane="L0_READONLY", task_kind="repo_scan")

    def pulse(self, status="IDLE"):
        self.client.post("/api/v1/cockpit/mcp/heartbeat", headers=self.worker, json={
            "client_app": "antigravity", "model_id": MODEL, "session_id": "inspector", "live_status": status,
        }).raise_for_status()

    def send(self, *, task=None, key="readonly-once", **updates):
        task = task or self.task
        return self.client.post(ASSIGN, headers={**self.owner, "Idempotency-Key": key}, json={
            "task_id": task["task_id"], "revision": task["updated_at"], "member_id": "inspector",
            "model": MODEL, "binding_id": self.binding_id, "lease_seconds": 120, **updates,
        })

    def report(self, attempt, event="ACCEPTED", report_id="claim-once", **args):
        ids = {k: attempt[k] for k in ("task_id", "attempt_id", "dispatch_id")}
        return self.client.post(REPORT, headers=self.worker, json={
            **ids, "report_id": report_id, "event_type": event, **args,
        })

    def test_fresh_owner_enrollment_and_quota_required_even_after_listing(self):
        self.assertEqual(self.client.get(TARGETS, headers=self.worker).status_code, 403)
        self.assertEqual(self.send().status_code, 409)
        self.pulse("RUNNING_TOOL")
        self.assertEqual(self.send().status_code, 409)
        self.pulse()
        targets = self.client.get(TARGETS, headers=self.owner)
        self.assertTrue(targets.json()["members"][0]["ready"])
        self.assertNotIn("mcp_token", targets.text)
        with patch.object(self.engine, "_clock", return_value=self.engine._now() + 121):
            self.assertEqual(self.send().status_code, 409)
        for unavailable in ("UNKNOWN", "COOLDOWN", "EXHAUSTED"):
            self.engine.set_pool_state(pool_id="gemini", availability=unavailable)
            self.assertIn(self.send().status_code, (403, 409))
        self.engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        self.assertEqual(self.send(model="gemini-neon").status_code, 403)
        self.assertEqual(self.send(binding_id="another").status_code, 403)
        self.assertEqual(self.send(revision="previous").status_code, 409)
        self.assertEqual(self.send(workspace_path="/usr").status_code, 422)
        self.assertEqual(self.send(lease_seconds=3600).status_code, 403)
        self.assertEqual(self.engine.list_attempts(), [])
        self.assertFalse(self.client.get(ASSIGN, headers=self.worker).json()["assignments"])

    def test_disallow_write_or_auto_review_and_enrollment_change(self):
        self.pulse()
        for params in ({"lane": "L1_STANDARD"}, {"lane": "L0_READONLY", "task_kind": "core_engine"},
                       {"lane": "L0_READONLY", "preapproved_reviewer_model": MODEL}):
            task = self.engine.create_task(actor="owner", objective="另一个任务", **params)
            self.assertEqual(self.send(task=task).status_code, 403)
        attempt = self.send().json()["attempt"]
        self.client.post("/api/hub/org/members", headers=self.owner, json={
            "member_id": "inspector", "name": "inspector", "provider": "antigravity", "role": "implementer",
            "group_id": "meowai", "mcp_binding_id": self.binding_id,
            "client_kind": "antigravity", "model": MODEL, "session_id": "inspector", "permissions": [],
        }).raise_for_status()
        self.assertEqual(self.client.get(TARGETS, headers=self.owner).json()["members"], [])
        self.assertEqual(self.client.get(ASSIGN, headers=self.worker).status_code, 403)
        self.assertEqual(self.report(attempt).status_code, 403)
        self.assertEqual(self.engine.get_attempt(attempt["attempt_id"])["status"], "DISPATCHING")

    def test_racing_dispatch_and_claim_create_one_offer_and_one_receipt(self):
        self.pulse()
        with ThreadPoolExecutor(max_workers=6) as pool:
            receipts = list(pool.map(lambda _: self.send(), range(6)))
            self.assertEqual(sorted(r.status_code for r in receipts), [200] * 5 + [201])
            self.assertEqual(len({r.json()["attempt"]["attempt_id"] for r in receipts}), 1)
            att = receipts[0].json()["attempt"]
            claims = list(pool.map(lambda _: self.report(att).json()["outcome"], range(6)))
            self.assertEqual(claims.count("RECORDED"), 1)
            self.assertEqual(claims.count("DUPLICATE"), 5)
        other = self.engine.create_task(actor="owner", objective="另一项检查", lane="L0_READONLY")
        self.assertEqual(self.send(task=other, key="second-key").status_code, 409)
        self.assertEqual(self.send(task=other).status_code, 409)
        self.assertEqual(self.report(att, report_id="new-claim").status_code, 409)
        self.assertEqual(self.report(att, "COMPLETED_READONLY", "no-proof", payload={"summary": "缺少证据"}).status_code, 422)
        self.assertEqual(self.report(att, "QA_PASSED", "qa", commit_sha="a" * 40).status_code, 403)
        self.assertEqual(self.report(att, "PROGRESS", "bad", payload={"internal": {"text": "test"}}).status_code, 422)
        self.assertEqual(self.report(att, "CANCELLED", "forged",
                                     payload={"reason": "readonly_completed_slot_released"}).status_code, 422)
        self.assertEqual(self.report(att, "FAILED", "failure", payload={"reason": "缺少上下文"}).status_code, 200)
        self.engine.set_pool_state(pool_id="gemini", availability="UNKNOWN")
        self.assertEqual(self.send().json()["outcome"], "ALREADY_ACCEPTED")
        self.assertEqual(len(self.engine.list_attempts()), 1)

    def test_withdraw_before_and_after_a_readonly_claim(self):
        self.pulse()
        def cancel(att):
            path = "/api/v1/engine/attempts/" + att["attempt_id"] + "/cancel"
            return self.client.post(path, headers=self.owner, json={
                "task_id": att["task_id"], "dispatch_id": att["dispatch_id"],
                "reason": "withdraw", "force_release": True})
        att = self.send().json()["attempt"]
        self.assertEqual(cancel(att).json()["outcome"], "CANCELLED")
        self.assertEqual(self.report(att).status_code, 409)
        t2 = self.engine.create_task(actor="owner", objective="just claimed", lane="L0_READONLY")
        att = self.send(task=t2, key="cancel-after-claim").json()["attempt"]
        self.report(att).raise_for_status()
        self.assertEqual(cancel(att).json()["outcome"], "CANCEL_REQUESTED")
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)
        self.assertEqual(self.report(att, "COMPLETED_READONLY", "late", payload={"summary": "late"},
                                     evidence_ref="readme.txt").status_code, 409)
        self.report(att, "CANCELLED", "stopped").raise_for_status()
        self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 0)

    def test_simultaneous_claim_and_withdraw_never_release_a_claimed_worker(self):
        self.pulse()
        att = self.send().json()["attempt"]
        gate = Barrier(2, timeout=10)
        def claim():
            gate.wait()
            return self.report(att)
        def cancel():
            gate.wait()
            return self.client.post(ENGINE + "/attempts/" + att["attempt_id"] + "/cancel",
                                    headers=self.owner, json={"task_id": att["task_id"],
                                    "dispatch_id": att["dispatch_id"], "reason": "race", "force_release": True})
        with ThreadPoolExecutor(max_workers=2) as workers:
            a, b = workers.submit(claim), workers.submit(cancel)
            taken, withdrawn = a.result(timeout=15), b.result(timeout=15)
        withdrawn.raise_for_status()
        if taken.status_code == 200:
            self.assertEqual(withdrawn.json()["outcome"], "CANCEL_REQUESTED")
            self.assertEqual(self.engine.get_pool_state("gemini")["in_use_slots"], 1)
            self.report(att, "CANCELLED", "worker-stopped").raise_for_status()
        else:
            self.assertEqual(taken.status_code, 409, taken.text)
            self.assertEqual(withdrawn.json()["outcome"], "CANCELLED")
        self.assertIsNone(self.engine.get_task(att["task_id"])["active_attempt_id"])

    def test_expired_lease_requires_stop_and_cannot_be_extended_by_a_late_report(self):
        self.pulse()
        att = self.send().json()["attempt"]
        self.report(att).raise_for_status()
        with patch.object(self.engine, "_clock", return_value=self.engine._now() + 125):
            self.engine.reconcile_timeouts()
            item, = self.client.get(ASSIGN, headers=self.worker).json()["assignments"]
            self.assertTrue(item["stop_required"])
            for event in ("PROGRESS", "FAILED", "COMPLETED_READONLY"):
                late = self.report(att, event, "late", payload={"summary": "超时"}, evidence_ref="local.txt")
                self.assertEqual(late.status_code, 409, late.text)
            self.assertEqual(self.engine.get_task(att["task_id"])["active_attempt_id"], att["attempt_id"])
            self.assertEqual(self.report(att, "CANCELLED", "stopped").json()["outcome"], "RECORDED")
            self.assertIsNone(self.engine.get_task(att["task_id"])["active_attempt_id"])
