"""M1 tests: Dedicated Hydrogen independent QA route via 8770 -> Worktree -> 8766 -> autonomous report.

Verifies:
1. Dedicated QA route binds an independent Hydrogen session (L2; verifiable model/effort only),
   prepares a clean detached read-only worktree at target_commit_sha, dispatches read-only QA prompt
   through 8766, and records autonomous QA_PASSED / QA_FAILED via X-Session-Token without touching task.status.
2. Self-review and Neon fallback are strictly forbidden:
   - Cannot dispatch QA to gemini-neon (`403 QA_ROUTE_ONLY` / `SELF_REVIEW_FORBIDDEN`).
   - Cannot reuse original Neon executor's conversation/session for QA (`403 SELF_REVIEW_FORBIDDEN`).
   - When Hydrogen is unavailable, QA pauses (`503 QA_PAUSED`, `qa.paused` event with `fallback_to_neon=False`,
     zero messages sent to Neon, slot & temporary worktree cleanly released).
3. Role boundaries: Neon dev attempt cannot report `QA_PASSED`/`QA_FAILED`; Hydrogen cannot forge `VERIFIED`.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.engine import EngineError, V1ControlEngine

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "m1-hydrogen-owner-secret-" + "b" * 24


class _FakeAntigravityApi:
    def __init__(self, *, fail_conv: str = "", extra_meta_by_conv: dict[str, dict] | None = None) -> None:
        self.fail_conv = fail_conv
        self.extra_meta_by_conv = dict(extra_meta_by_conv or {})
        self.sent: list[dict] = []

        self.grants = {}  # Only this injected, offline host sees credentials.

    def deliver_report_grant(self, *, token, attempt_id, **binding):
        if attempt_id in self.grants:
            raise AssertionError("duplicate private delivery")
        self.grants[attempt_id] = token
        return True

    def get_conversation_metadata(self, conversation_id: str) -> dict:
        if conversation_id == self.fail_conv:
            raise EngineError(503, "UNAVAILABLE", "Hydrogen conversation unreachable")
        base = {
            "rootConversationId": conversation_id,
            "interactionMode": "INTERACTION_MODE_INTERACTIVE",
            "workspaceUris": ["file:///workspace"],
        }
        dev = conversation_id.startswith("conv-neon")
        base.update(verifiedModel="gemini-4-neon-high" if dev else "gemini-4-hydrogen-medium",
                    verifiedEffort="high" if dev else "medium")
        if conversation_id in self.extra_meta_by_conv:
            base.update(self.extra_meta_by_conv[conversation_id])
        return base

    def send_message(self, conversation_id: str, content: str, *, title: str = "", as_user: bool = False) -> dict:
        if conversation_id == self.fail_conv:
            raise EngineError(503, "UNAVAILABLE", "Hydrogen send_message failed")
        self.sent.append({"conversation_id": conversation_id, "title": title, "as_user": as_user, "content": content})
        return {"ok": True}


class M1HydrogenQaRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        # Create clean local git repo with base commit + candidate commit
        self.repo = self.root / "sample-repo"
        self.repo.mkdir()
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo / "tools").mkdir()
        (self.repo / "tools" / "test_resource_filters.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
            "if __name__ == '__main__': unittest.main()\n",
            encoding="utf-8",
        )
        self._git("add", ".")
        self._git("commit", "-m", "base commit")
        self.base_sha = self._git("rev-parse", "HEAD").strip()

        (self.repo / "tools" / "test_resource_filters.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
            "    def test_extra(self): self.assertEqual(2, 1 + 1)\n"
            "if __name__ == '__main__': unittest.main()\n",
            encoding="utf-8",
        )
        self._git("add", ".")
        self._git("commit", "-m", "candidate commit by neon")
        self.candidate_sha = self._git("rev-parse", "HEAD").strip()

        self.v1_db = self.root / "v1.sqlite3"
        self.brain_dir = self.root / "agy-brain"
        self.brain_dir.mkdir()
        self.shared_engine = V1ControlEngine(self.v1_db, agy_brain_dir=self.brain_dir)
        self.addCleanup(self.shared_engine.close)
        self.fake_agy = _FakeAntigravityApi(
            fail_conv="conv-hydrogen-offline",
            extra_meta_by_conv={
                "conv-meta-wrong-model": {"verifiedModel": "gemini-4-neon-high", "verifiedEffort": "high"}
            },
        )
        self.wt_root = self.root / "worktrees"
        self.ev_root = self.root / "evidence"
        self.repo_paths = {"sample": self.repo}

        self.bridge_app = build_app(
            self.root / "bridge8766",
            Config(mode="bridge"),
            port=8766,
            v1_engine=self.shared_engine,
            agentapi_client=self.fake_agy,
            repo_paths=self.repo_paths,
            worktrees_root=self.wt_root,
            evidence_root=self.ev_root,
            brain_dir=self.brain_dir,
        )
        cm = TestClient(self.bridge_app, base_url="http://127.0.0.1:8766")
        self.bridge = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        async def fwd_to_8766(req: httpx.Request):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.bridge_app),
                base_url="http://127.0.0.1:8766",
            ) as c:
                return await c.request(
                    req.method,
                    req.url.raw_path.decode(),
                    headers=dict(req.headers),
                    content=req.content,
                )

        self.boot = self.root / "boot"
        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(fwd_to_8766),
            bridge_tokens={"neon": self.bridge_app.state.tokens["leader"]},
            state_dir=self.root / "hub",
            bootstrap_dir=self.boot,
            require_default_leader=False,
            v1_db_path=self.v1_db,
            owner_token=OWNER_TOKEN,
            cockpit_brain_dir=self.brain_dir,
            repo_paths=self.repo_paths,
            worktrees_root=self.wt_root,
            evidence_root=self.ev_root,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _git(self, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True)
        return proc.stdout

    def _owner_headers(self, idem: str | None = None) -> dict[str, str]:
        h = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        if idem:
            h["Idempotency-Key"] = idem
        return h

    def _grant_override(self, task_id: str) -> str:
        res = self.hub.post(
            "/api/v1/engine/overrides",
            json={
                "reason": "M1 live Hydrogen QA channel acceptance",
                "account_ref": "google-ai-pro-owner",
                "pool_id": "gemini",
                "task_id": task_id,
                "ttl_seconds": 300,
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()["override_id"]

    def test_hydrogen_dedicated_qa_route_readonly_review_and_autonomous_report(self) -> None:
        # 1. Create a task and simulate completed Neon execution reaching VERIFIED on candidate_sha
        t_res = self.hub.post(
            "/api/v1/engine/tasks",
            json={
                "objective": "Independent QA review of candidate filter test commit",
                "repo_ref": "sample",
                "base_sha": self.base_sha,
                "verify_cmd_id": "test_resource_filters",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(t_res.status_code, 201, t_res.text)
        tid = t_res.json()["task_id"]

        # Neon runs dev attempt on conv-neon-dev-01
        ov_neon = self._grant_override(tid)
        d_neon = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-neon",
                "effort": "high",
                "override_id": ov_neon,
                "conversation_id": "conv-neon-dev-01",
            },
            headers=self._owner_headers("m1-dev-disp-0001"),
        )
        self.assertEqual(d_neon.status_code, 201, d_neon.text)
        neon_att = d_neon.json()["attempt"]
        neon_sess = d_neon.json()["bridge_dispatch"]["session"]
        neon_tok = self.fake_agy.grants[neon_att["attempt_id"]]

        # Neon CANNOT report QA_PASSED (role boundary)
        bad_qa = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": tid,
                "attempt_id": neon_att["attempt_id"],
                "dispatch_id": neon_att["dispatch_id"],
                "report_id": "rep-neon-bad-qa",
                "session_id": neon_sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": neon_tok},
        )
        self.assertEqual(bad_qa.status_code, 403)
        self.assertEqual(bad_qa.json()["code"], "FORBIDDEN_ROLE_TRANSITION")

        # Neon commits its change inside its own isolated worktree to produce candidate_sha
        neon_wt = Path(neon_att["workspace_path"])
        (neon_wt / "tools" / "test_resource_filters.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
            "    def test_extra(self): self.assertEqual(2, 1 + 1)\n"
            "if __name__ == '__main__': unittest.main()\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(neon_wt), "add", "."], check=True)
        subprocess.run(["git", "-C", str(neon_wt), "commit", "-m", "neon isolated commit"], check=True, capture_output=True)
        neon_commit_sha = subprocess.run(["git", "-C", str(neon_wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.candidate_sha = neon_commit_sha

        self._write_transcript_records("conv-neon-dev-01", [
            {"type": "SYSTEM_MESSAGE", "content": "dispatch_id=" + neon_att["dispatch_id"]},
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
        ])
        # Neon reports SUBMITTED -> Verifier runs automatically -> VERIFIED
        rep_neon = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": tid,
                "attempt_id": neon_att["attempt_id"],
                "dispatch_id": neon_att["dispatch_id"],
                "report_id": "rep-neon-sub-01",
                "session_id": neon_sess["session_id"],
                "event_type": "SUBMITTED",
                "commit_sha": self.candidate_sha,
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": neon_tok},
        )
        self.assertEqual(rep_neon.status_code, 200, rep_neon.text)
        self.assertEqual(rep_neon.json()["verification"]["task_status"], "VERIFIED", rep_neon.text)

        # 2. Reject self-review: QA route rejects gemini-neon AND rejects reusing Neon's conversation
        r_self_model = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={"task_id": tid, "model": "gemini-neon", "conversation_id": "conv-hydrogen-qa-01"},
            headers=self._owner_headers("m1-qa-self-model"),
        )
        self.assertEqual(r_self_model.status_code, 403)
        self.assertEqual(r_self_model.json()["code"], "SELF_REVIEW_FORBIDDEN")

        r_self_conv = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={"task_id": tid, "model": "gemini-hydrogen", "conversation_id": "conv-neon-dev-01"},
            headers=self._owner_headers("m1-qa-self-conv"),
        )
        self.assertEqual(r_self_conv.status_code, 403)
        self.assertEqual(r_self_conv.json()["code"], "SELF_REVIEW_FORBIDDEN")

        # 3. Re-plan against the verified SHA with a fresh synthetic pool.
        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1)
        request = dict(task_id=tid, kind="regression_test")
        preview = self.hub.post("/api/v1/engine/team/preview", json=request, headers=self._owner_headers()).json()
        self.assertEqual(preview["stage"], "qa")
        self.assertEqual(preview["sha"], self.candidate_sha)
        self.assertEqual(preview["blockers"] + preview["runtime"], [])
        selection = dict(request, revision=preview["revision"], selected_model=preview["model"],
                         selected_reviewer=preview["reviewer"])
        d_qa = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "selection": selection, "target_commit_sha": preview["sha"],
                "conversation_id": "conv-hydrogen-qa-01",
            },
            headers=self._owner_headers("m1-qa-disp-0001"),
        )
        self.assertEqual(d_qa.status_code, 201, d_qa.text)
        qa_body = d_qa.json()
        self.assertEqual(qa_body["dispatch_mode"], "qa_readonly")
        self.assertEqual(qa_body["target_commit_sha"], self.candidate_sha)
        qa_att = qa_body["attempt"]
        qa_sess = qa_body["bridge_dispatch"]["session"]
        self.assertEqual(qa_att["model_id"], "gemini-hydrogen")
        self.assertEqual(qa_sess["trust_level"], "L3")
        self.assertEqual(qa_sess["verified_model"], "gemini-hydrogen")
        self.assertEqual(qa_sess["verified_effort"], "medium")
        self.assertNotIn("session_token", qa_body["bridge_dispatch"])
        qa_msg = self.fake_agy.sent[-1]
        self.assertEqual(qa_msg["conversation_id"], "conv-hydrogen-qa-01")
        self.assertIn("mode=qa_readonly", qa_msg["content"])
        self.assertIn("STRICTLY READ-ONLY", qa_msg["content"])
        self.assertIn(f"target_commit_sha={self.candidate_sha}", qa_msg["content"])
        self.assertNotIn("session_token_file=", qa_msg["content"])

        # Worktree was checked out cleanly at candidate_sha
        qa_wt = Path(qa_body["worktree"]["worktree_path"])
        head_sha = subprocess.run(["git", "-C", str(qa_wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head_sha, self.candidate_sha)

        qa_tok = self.fake_agy.grants[qa_att["attempt_id"]]
        self.assertFalse((self.wt_root / "session-tokens").exists())
        forbid_ver = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": tid,
                "attempt_id": qa_att["attempt_id"],
                "dispatch_id": qa_att["dispatch_id"],
                "report_id": "rep-qa-forbid",
                "session_id": qa_sess["session_id"],
                "event_type": "VERIFIED",
                "commit_sha": self.candidate_sha,
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": qa_tok},
        )
        self.assertEqual(forbid_ver.status_code, 403)
        self.assertEqual(forbid_ver.json()["code"], "FORBIDDEN_ROLE_TRANSITION")

        # Seed dispatch-scoped Hydrogen transcript evidence for this QA attempt
        self._write_transcript_records(
            "conv-hydrogen-qa-01",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={qa_att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )

        # Reporting wrong commit_sha (not matching target_commit_sha) -> 409 QA_SHA_MISMATCH
        bad_sha = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": tid,
                "attempt_id": qa_att["attempt_id"],
                "dispatch_id": qa_att["dispatch_id"],
                "report_id": "rep-qa-wrong-sha",
                "session_id": qa_sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.base_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.base_sha, "summary": "wrong sha"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": qa_tok},
        )
        self.assertEqual(bad_sha.status_code, 409, bad_sha.text)
        self.assertEqual(bad_sha.json()["code"], "QA_SHA_MISMATCH")

        # Hydrogen autonomously reports QA_PASSED -> recorded cleanly, slot freed, task stays VERIFIED (awaiting Owner)
        rep_qa = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": tid,
                "attempt_id": qa_att["attempt_id"],
                "dispatch_id": qa_att["dispatch_id"],
                "report_id": "rep-qa-pass-01",
                "session_id": qa_sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {
                    "verdict": "PASSED",
                    "checked_sha": self.candidate_sha,
                    "summary": "Read-only QA verified 2/2 tests and clean diff.",
                    "findings": [],
                },
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": qa_tok},
        )
        self.assertEqual(rep_qa.status_code, 200, rep_qa.text)
        self.assertEqual(rep_qa.json()["status"], "RECORDED")
        self.assertNotIn("verification", rep_qa.json())  # Read-only QA does not re-run Verifier

        # Verify task remains VERIFIED with original Neon verified_attempt_id intact, slot freed, and qa.passed event recorded
        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=self._owner_headers()).json()
        self.assertEqual(detail["task"]["status"], "VERIFIED")
        self.assertEqual(detail["task"]["verified_attempt_id"], neon_att["attempt_id"])
        self.assertIsNone(detail["task"]["active_attempt_id"])
        ev_types = [e["event_type"] for e in detail["events"]]
        self.assertIn("qa.dispatched", ev_types)
        self.assertIn("qa.passed", ev_types)
        pool = self.hub.get("/api/v1/engine/pools/gemini", headers=self._owner_headers()).json()
        self.assertEqual(pool["in_use_slots"], 0)

    def test_transcript_repeated_dispatch_marker_cannot_hide_earlier_model_steps(self):
        from meowteam.v1.qa_evidence import inspect_dispatch_execution_model
        records = [
            {"type": "SYSTEM_MESSAGE", "content": "dispatch_id=duplicate-marker"},
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            {"type": "USER_INPUT", "content": "dispatch_id=duplicate-marker", "model": "gemini-4-hydrogen-medium"},
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
        ]
        self._write_transcript_records("conv-repeat", records)
        observed = inspect_dispatch_execution_model(brain_dir=self.brain_dir, conversation_id="conv-repeat",
                                                    dispatch_id="duplicate-marker")
        self.assertEqual(set(observed["observed_models"]), {"gemini-4-neon-high", "gemini-4-hydrogen-medium"})
        self._write_transcript_records("conv-repeat", records + [
            {"type": "SYSTEM_MESSAGE", "content": "dispatch_id=another-job"},
            {"type": "SYSTEM_MESSAGE", "content": "dispatch_id=duplicate-marker"},
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
        ])
        self.assertFalse(inspect_dispatch_execution_model(brain_dir=self.brain_dir, conversation_id="conv-repeat",
                                                        dispatch_id="duplicate-marker")["evidence_found"])

    def _write_transcript_records(self, conv_id: str, records: list[dict]) -> None:
        log_dir = self.brain_dir / conv_id / ".system_generated" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
            encoding="utf-8",
        )

    def test_bind_rejects_mismatched_trusted_metadata_and_report_verifies_dispatch_scoped_model_and_effort(self) -> None:
        # 1. Bind-time trusted metadata mismatch -> 403 SESSION_MISMATCH
        bad_bind = self.bridge.post(
            "/api/v1/bridge/sessions/bind",
            json={
                "conversation_id": "conv-meta-wrong-model",
                "requested_model": "gemini-hydrogen",
                "requested_effort": "medium",
            },
            headers={
                "Authorization": f"Bearer {self.bridge_app.state.tokens['leader']}",
                "Origin": "http://127.0.0.1:8766",
            },
        )
        self.assertEqual(bad_bind.status_code, 403, bad_bind.text)
        self.assertEqual(bad_bind.json()["code"], "SESSION_MISMATCH")

        # 2. Report-time QA model-family mismatch on THIS dispatch_id -> 409 QA_MODEL_FAMILY_MISMATCH (cannot count as QA!)
        t1 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "QA family mismatch test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov1 = self._grant_override(t1["task_id"])
        d1 = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t1["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov1,
                "conversation_id": "conv-qa-mismatch-01",
            },
            headers=self._owner_headers("m1-qa-fam-mismatch"),
        ).json()
        att1 = d1["attempt"]
        sess1 = d1["bridge_dispatch"]["session"]
        tok1 = self.fake_agy.grants[att1["attempt_id"]]

        # Transcript has an OLD Hydrogen turn, then THIS dispatch_id ran on Neon -> MUST reject as QA_MODEL_FAMILY_MISMATCH!
        self._write_transcript_records(
            "conv-qa-mismatch-01",
            [
                {"type": "USER_INPUT", "content": "dispatch_id=old-other-dispatch"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
                {"type": "USER_INPUT", "content": f"dispatch_id={att1['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            ],
        )
        rep_bad = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t1["task_id"],
                "attempt_id": att1["attempt_id"],
                "dispatch_id": att1["dispatch_id"],
                "report_id": "rep-qa-fam-bad",
                "session_id": sess1["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "should fail family check"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok1},
        )
        self.assertEqual(rep_bad.status_code, 409, rep_bad.text)
        self.assertEqual(rep_bad.json()["code"], "QA_MODEL_FAMILY_MISMATCH")
        evs_bad = self.hub.get(f"/api/v1/engine/tasks/{t1['task_id']}", headers=self._owner_headers()).json()["events"]
        self.assertNotIn("qa.passed", [e["event_type"] for e in evs_bad])
        self.assertTrue(
            any(e["event_type"] == "audit.rejected" and e["payload_summary"].get("code") == "QA_MODEL_FAMILY_MISMATCH" for e in evs_bad)
        )
        # Release slot for next sub-case
        self.shared_engine.fail_attempt(attempt_id=att1["attempt_id"], dispatch_id=att1["dispatch_id"], reason="rejected")

        # 3. Same family (Hydrogen) with effort deviation (requested medium, observed tiered-high) -> RECORDED with deviation!
        t2 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "QA effort deviation test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov2 = self._grant_override(t2["task_id"])
        d2 = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t2["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov2,
                "conversation_id": "conv-qa-effort-dev-02",
            },
            headers=self._owner_headers("m1-qa-eff-dev"),
        ).json()
        att2 = d2["attempt"]
        sess2 = d2["bridge_dispatch"]["session"]
        self.assertEqual(sess2["trust_level"], "L3")
        tok2 = self.fake_agy.grants[att2["attempt_id"]]

        # Transcript has OLD Neon turn (ignored!), then THIS dispatch_id ran on gemini-4-hydrogen-tiered-high
        self._write_transcript_records(
            "conv-qa-effort-dev-02",
            [
                {"type": "USER_INPUT", "content": "dispatch_id=unrelated-old-neon"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
                {"type": "USER_INPUT", "content": f"dispatch_id={att2['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-tiered-high"},
            ],
        )
        rep_dev = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t2["task_id"],
                "attempt_id": att2["attempt_id"],
                "dispatch_id": att2["dispatch_id"],
                "report_id": "rep-qa-eff-dev-01",
                "session_id": sess2["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "Hydrogen tiered-high QA passed"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok2},
        )
        self.assertEqual(rep_dev.status_code, 200, rep_dev.text)
        mv = rep_dev.json()["model_verification"]
        self.assertTrue(mv["family_matched"])
        self.assertTrue(mv["effort_deviation"])
        self.assertEqual(mv["requested_effort"], "medium")
        self.assertEqual(mv["observed_effort"], "tiered-high")
        self.assertEqual(mv["observed_model"], "gemini-4-hydrogen-tiered-high")
        self.assertEqual(mv["session_trust_level"], "L3")  # execution evidence still checked separately

        # 4. Exact match (gemini-4-hydrogen-medium for effort=medium) -> family_matched=True, effort_deviation=False!
        t3 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "QA exact match test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov3 = self._grant_override(t3["task_id"])
        d3 = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t3["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov3,
                "conversation_id": "conv-qa-exact-03",
            },
            headers=self._owner_headers("m1-qa-exact-03"),
        ).json()
        att3 = d3["attempt"]
        sess3 = d3["bridge_dispatch"]["session"]
        tok3 = self.fake_agy.grants[att3["attempt_id"]]
        # agentapi send-message logs dispatch prompts as SYSTEM_MESSAGE
        self._write_transcript_records(
            "conv-qa-exact-03",
            [
                {"type": "USER_INPUT", "content": "initial stand-by prompt"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att3['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        rep_ok = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t3["task_id"],
                "attempt_id": att3["attempt_id"],
                "dispatch_id": att3["dispatch_id"],
                "report_id": "rep-qa-exact-01",
                "session_id": sess3["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "Hydrogen medium exact match"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok3},
        )
        self.assertEqual(rep_ok.status_code, 200, rep_ok.text)
        mv3 = rep_ok.json()["model_verification"]
        self.assertEqual(mv3["scope_matched_by"], "dispatch_id_marker")
        self.assertTrue(mv3["family_matched"])
        self.assertFalse(mv3["effort_deviation"])
        self.assertEqual(mv3["observed_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(mv3["observed_effort"], "medium")

    def test_late_transcript_stays_pending_and_allows_retry_with_original_report_id(self) -> None:
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Late log QA retry test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-late-log-01",
            },
            headers=self._owner_headers("m1-qa-late-log-01"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        tok = self.fake_agy.grants[att["attempt_id"]]

        report_payload = {
            "task_id": t["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "report_id": "rep-late-original-id-01",
            "session_id": sess["session_id"],
            "event_type": "QA_PASSED",
            "commit_sha": self.candidate_sha,
            "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "QA passed after late flush"},
        }

        # 1. Before transcript flushes -> 202 PENDING_VERIFICATION (QA_EVIDENCE_PENDING), attempt stays RUNNING, report_id NOT consumed!
        r_pending = self.bridge.post(
            "/api/v1/bridge/report",
            json=report_payload,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_pending.status_code, 202, r_pending.text)
        self.assertEqual(r_pending.json()["status"], "PENDING_VERIFICATION")
        self.assertEqual(r_pending.json()["code"], "QA_EVIDENCE_PENDING")
        self.assertTrue(r_pending.json()["retryable"])
        self.assertEqual(r_pending.json()["attempt"]["status"], "RUNNING")

        evs_pending = self.hub.get(f"/api/v1/engine/tasks/{t['task_id']}", headers=self._owner_headers()).json()["events"]
        self.assertNotIn("qa.passed", [e["event_type"] for e in evs_pending])
        self.assertIn("qa.evidence_pending", [e["event_type"] for e in evs_pending])

        # 2. Transcript arrives later with explicit dispatch_id marker + Hydrogen model -> retry with EXACT SAME report_id succeeds!
        self._write_transcript_records(
            "conv-qa-late-log-01",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_ok = self.bridge.post(
            "/api/v1/bridge/report",
            json=report_payload,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["status"], "RECORDED")
        self.assertTrue(r_ok.json()["model_verification"]["family_matched"])
        self.assertFalse(r_ok.json()["model_verification"]["effort_deviation"])

        # 3. Third replay with same report_id is cleanly deduplicated as DUPLICATE
        r_dup = self.bridge.post(
            "/api/v1/bridge/report",
            json=report_payload,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_dup.status_code, 200, r_dup.text)
        self.assertEqual(r_dup.json()["status"], "DUPLICATE")

    def test_stale_old_dispatch_record_without_current_marker_cannot_pass_by_time_window(self) -> None:
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Old dispatch record must not pass via time window", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-stale-only-01",
            },
            headers=self._owner_headers("m1-qa-current-disp-02"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        tok = self.fake_agy.grants[att["attempt_id"]]

        # Transcript has a Hydrogen step with a FUTURE timestamp (> attempt.created_at),
        # BUT only under an OLD dispatch_id (missing current dispatch_id marker!) -> MUST NOT pass!
        self._write_transcript_records(
            "conv-qa-stale-only-01",
            [
                {"type": "SYSTEM_MESSAGE", "created_at": "2099-01-01T00:00:00Z", "content": "dispatch_id=old-previous-dispatch-999"},
                {"type": "PLANNER_RESPONSE", "created_at": "2099-01-01T00:00:05Z", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_res = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t["task_id"],
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "report_id": "rep-stale-only-01",
                "session_id": sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "should stay pending"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_res.status_code, 202, r_res.text)
        self.assertEqual(r_res.json()["code"], "QA_EVIDENCE_PENDING")
        evs = self.hub.get(f"/api/v1/engine/tasks/{t['task_id']}", headers=self._owner_headers()).json()["events"]
        self.assertNotIn("qa.passed", [e["event_type"] for e in evs])

    def test_8770_direct_engine_reports_enforces_same_qa_dispatch_model_and_sha_checks(self) -> None:
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "8770 direct report QA gate", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-direct-8770",
            },
            headers=self._owner_headers("m1-qa-8770-direct"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        direct_headers = {"Origin": "http://127.0.0.1:8770", "X-Session-Token": self.fake_agy.grants[att["attempt_id"]]}

        # 1. Direct 8770 report with wrong commit_sha -> 409 QA_SHA_MISMATCH
        r_sha = self.hub.post(
            "/api/v1/engine/reports",
            json={
                "task_id": t["task_id"],
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "report_id": "rep-8770-sha-bad",
                "session_id": sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.base_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.base_sha},
            },
            headers=direct_headers,
        )
        self.assertEqual(r_sha.status_code, 409, r_sha.text)
        self.assertEqual(r_sha.json()["code"], "QA_SHA_MISMATCH")

        # 2. Direct 8770 report before transcript exists -> 202 PENDING_VERIFICATION (original report_id preserved)
        valid_direct_body = {
            "task_id": t["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "report_id": "rep-8770-direct-01",
            "session_id": sess["session_id"],
            "event_type": "QA_PASSED",
            "commit_sha": self.candidate_sha,
            "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "8770 direct QA report"},
        }
        r_pend = self.hub.post("/api/v1/engine/reports", json=valid_direct_body, headers=direct_headers)
        self.assertEqual(r_pend.status_code, 202, r_pend.text)
        self.assertEqual(r_pend.json()["code"], "QA_EVIDENCE_PENDING")

        # 3. Transcript shows Neon instead of Hydrogen for this dispatch_id -> 409 QA_MODEL_FAMILY_MISMATCH via 8770!
        self._write_transcript_records(
            "conv-qa-direct-8770",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            ],
        )
        r_fam = self.hub.post("/api/v1/engine/reports", json=valid_direct_body, headers=direct_headers)
        self.assertEqual(r_fam.status_code, 409, r_fam.text)
        self.assertEqual(r_fam.json()["code"], "QA_MODEL_FAMILY_MISMATCH")

        # 4. Transcript has valid Hydrogen for this dispatch_id -> retry with SAME report_id succeeds (200 RECORDED)!
        self._write_transcript_records(
            "conv-qa-direct-8770",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_ok = self.hub.post("/api/v1/engine/reports", json=valid_direct_body, headers=direct_headers)
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["outcome"], "RECORDED")
        self.assertTrue(r_ok.json()["model_verification"]["family_matched"])
        self.assertTrue(r_ok.json()["model_verification"]["sha_matched"])
        self.assertFalse(r_ok.json()["model_verification"]["effort_deviation"])

    def test_hydrogen_unavailable_pauses_qa_and_never_falls_back_to_neon(self) -> None:
        t_res = self.hub.post(
            "/api/v1/engine/tasks",
            json={
                "objective": "Standalone read-only QA on existing SHA when Hydrogen is offline",
                "repo_ref": "sample",
                "base_sha": self.candidate_sha,
                "verify_cmd_id": "test_resource_filters",
            },
            headers=self._owner_headers(),
        )
        tid = t_res.json()["task_id"]
        ov = self._grant_override(tid)
        sent_before = len(self.fake_agy.sent)

        # Attempt QA dispatch to unreachable Hydrogen conversation -> 503 QA_PAUSED, ZERO fallback to Neon!
        res = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": tid,
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "override_id": ov,
                "conversation_id": "conv-hydrogen-offline",
            },
            headers=self._owner_headers("m1-qa-offline-01"),
        )
        self.assertEqual(res.status_code, 503, res.text)
        body = res.json()
        self.assertEqual(body["code"], "QA_PAUSED")
        self.assertFalse(body["fallback_to_neon"])
        self.assertEqual(len(self.fake_agy.sent), sent_before)  # Zero messages sent to Neon or any fallback!

        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=self._owner_headers()).json()
        self.assertIsNone(detail["task"]["active_attempt_id"])
        paused_events = [e for e in detail["events"] if e["event_type"] == "qa.paused"]
        self.assertEqual(len(paused_events), 1)
        self.assertFalse(paused_events[0]["payload_summary"]["fallback_to_neon"])
        pool = self.hub.get("/api/v1/engine/pools/gemini", headers=self._owner_headers()).json()
        self.assertEqual(pool["in_use_slots"], 0)

    def _write_transcript_records(self, conv_id: str, records: list[dict]) -> None:
        log_dir = self.brain_dir / conv_id / ".system_generated" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
            encoding="utf-8",
        )

    def test_bind_rejects_mismatched_trusted_metadata_and_report_verifies_dispatch_scoped_model_and_effort(self) -> None:
        # 1. Bind-time trusted metadata mismatch -> 403 SESSION_MISMATCH
        bad_bind = self.bridge.post(
            "/api/v1/bridge/sessions/bind",
            json={
                "conversation_id": "conv-meta-wrong-model",
                "requested_model": "gemini-hydrogen",
                "requested_effort": "medium",
            },
            headers={
                "Authorization": f"Bearer {self.bridge_app.state.tokens['leader']}",
                "Origin": "http://127.0.0.1:8766",
            },
        )
        self.assertEqual(bad_bind.status_code, 403, bad_bind.text)
        self.assertEqual(bad_bind.json()["code"], "SESSION_MISMATCH")

        # 2. Report-time QA model-family mismatch on THIS dispatch_id -> 409 QA_MODEL_FAMILY_MISMATCH (cannot count as QA!)
        t1 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "QA family mismatch test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov1 = self._grant_override(t1["task_id"])
        d1 = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t1["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov1,
                "conversation_id": "conv-qa-mismatch-01",
            },
            headers=self._owner_headers("m1-qa-fam-mismatch"),
        ).json()
        att1 = d1["attempt"]
        sess1 = d1["bridge_dispatch"]["session"]
        tok1 = self.fake_agy.grants[att1["attempt_id"]]

        # Transcript has an OLD Hydrogen turn, then THIS dispatch_id ran on Neon -> MUST reject as QA_MODEL_FAMILY_MISMATCH!
        self._write_transcript_records(
            "conv-qa-mismatch-01",
            [
                {"type": "USER_INPUT", "content": "dispatch_id=old-other-dispatch"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
                {"type": "USER_INPUT", "content": f"dispatch_id={att1['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            ],
        )
        rep_bad = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t1["task_id"],
                "attempt_id": att1["attempt_id"],
                "dispatch_id": att1["dispatch_id"],
                "report_id": "rep-qa-fam-bad",
                "session_id": sess1["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "should fail family check"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok1},
        )
        self.assertEqual(rep_bad.status_code, 409, rep_bad.text)
        self.assertEqual(rep_bad.json()["code"], "QA_MODEL_FAMILY_MISMATCH")
        evs_bad = self.hub.get(f"/api/v1/engine/tasks/{t1['task_id']}", headers=self._owner_headers()).json()["events"]
        self.assertNotIn("qa.passed", [e["event_type"] for e in evs_bad])
        self.assertTrue(
            any(e["event_type"] == "audit.rejected" and e["payload_summary"].get("code") == "QA_MODEL_FAMILY_MISMATCH" for e in evs_bad)
        )
        # Release slot for next sub-case
        self.shared_engine.fail_attempt(attempt_id=att1["attempt_id"], dispatch_id=att1["dispatch_id"], reason="rejected")

        # 3. Same family (Hydrogen) with effort deviation (requested medium, observed tiered-high) -> RECORDED with deviation!
        t2 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "QA effort deviation test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov2 = self._grant_override(t2["task_id"])
        d2 = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t2["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov2,
                "conversation_id": "conv-qa-effort-dev-02",
            },
            headers=self._owner_headers("m1-qa-eff-dev"),
        ).json()
        att2 = d2["attempt"]
        sess2 = d2["bridge_dispatch"]["session"]
        self.assertEqual(sess2["trust_level"], "L3")
        tok2 = self.fake_agy.grants[att2["attempt_id"]]

        # Transcript has OLD Neon turn (ignored!), then THIS dispatch_id ran on gemini-4-hydrogen-tiered-high
        self._write_transcript_records(
            "conv-qa-effort-dev-02",
            [
                {"type": "USER_INPUT", "content": "dispatch_id=unrelated-old-neon"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
                {"type": "USER_INPUT", "content": f"dispatch_id={att2['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-tiered-high"},
            ],
        )
        rep_dev = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t2["task_id"],
                "attempt_id": att2["attempt_id"],
                "dispatch_id": att2["dispatch_id"],
                "report_id": "rep-qa-eff-dev-01",
                "session_id": sess2["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "Hydrogen tiered-high QA passed"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok2},
        )
        self.assertEqual(rep_dev.status_code, 200, rep_dev.text)
        mv = rep_dev.json()["model_verification"]
        self.assertTrue(mv["family_matched"])
        self.assertTrue(mv["effort_deviation"])
        self.assertEqual(mv["requested_effort"], "medium")
        self.assertEqual(mv["observed_effort"], "tiered-high")
        self.assertEqual(mv["observed_model"], "gemini-4-hydrogen-tiered-high")
        self.assertEqual(mv["session_trust_level"], "L3")  # execution evidence still checked separately

        # 4. Exact match (gemini-4-hydrogen-medium for effort=medium) -> family_matched=True, effort_deviation=False!
        t3 = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "QA exact match test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov3 = self._grant_override(t3["task_id"])
        d3 = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t3["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov3,
                "conversation_id": "conv-qa-exact-03",
            },
            headers=self._owner_headers("m1-qa-exact-03"),
        ).json()
        att3 = d3["attempt"]
        sess3 = d3["bridge_dispatch"]["session"]
        tok3 = self.fake_agy.grants[att3["attempt_id"]]
        # agentapi send-message logs dispatch prompts as SYSTEM_MESSAGE
        self._write_transcript_records(
            "conv-qa-exact-03",
            [
                {"type": "USER_INPUT", "content": "initial stand-by prompt"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att3['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        rep_ok = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t3["task_id"],
                "attempt_id": att3["attempt_id"],
                "dispatch_id": att3["dispatch_id"],
                "report_id": "rep-qa-exact-01",
                "session_id": sess3["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "Hydrogen medium exact match"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok3},
        )
        self.assertEqual(rep_ok.status_code, 200, rep_ok.text)
        mv3 = rep_ok.json()["model_verification"]
        self.assertEqual(mv3["scope_matched_by"], "dispatch_id_marker")
        self.assertTrue(mv3["family_matched"])
        self.assertFalse(mv3["effort_deviation"])
        self.assertEqual(mv3["observed_model"], "gemini-4-hydrogen-medium")
        self.assertEqual(mv3["observed_effort"], "medium")

    def test_late_transcript_stays_pending_and_allows_retry_with_original_report_id(self) -> None:
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Late log QA retry test", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-late-log-01",
            },
            headers=self._owner_headers("m1-qa-late-log-01"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        tok = self.fake_agy.grants[att["attempt_id"]]

        report_payload = {
            "task_id": t["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "report_id": "rep-late-original-id-01",
            "session_id": sess["session_id"],
            "event_type": "QA_PASSED",
            "commit_sha": self.candidate_sha,
            "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "QA passed after late flush"},
        }

        # 1. Before transcript flushes -> 202 PENDING_VERIFICATION (QA_EVIDENCE_PENDING), attempt stays RUNNING, report_id NOT consumed!
        r_pending = self.bridge.post(
            "/api/v1/bridge/report",
            json=report_payload,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_pending.status_code, 202, r_pending.text)
        self.assertEqual(r_pending.json()["status"], "PENDING_VERIFICATION")
        self.assertEqual(r_pending.json()["code"], "QA_EVIDENCE_PENDING")
        self.assertTrue(r_pending.json()["retryable"])
        self.assertEqual(r_pending.json()["attempt"]["status"], "RUNNING")

        evs_pending = self.hub.get(f"/api/v1/engine/tasks/{t['task_id']}", headers=self._owner_headers()).json()["events"]
        self.assertNotIn("qa.passed", [e["event_type"] for e in evs_pending])
        self.assertIn("qa.evidence_pending", [e["event_type"] for e in evs_pending])

        # 2. Transcript arrives later with explicit dispatch_id marker + Hydrogen model -> retry with EXACT SAME report_id succeeds!
        self._write_transcript_records(
            "conv-qa-late-log-01",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_ok = self.bridge.post(
            "/api/v1/bridge/report",
            json=report_payload,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["status"], "RECORDED")
        self.assertTrue(r_ok.json()["model_verification"]["family_matched"])
        self.assertFalse(r_ok.json()["model_verification"]["effort_deviation"])

        # 3. Third replay with same report_id is cleanly deduplicated as DUPLICATE
        r_dup = self.bridge.post(
            "/api/v1/bridge/report",
            json=report_payload,
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_dup.status_code, 200, r_dup.text)
        self.assertEqual(r_dup.json()["status"], "DUPLICATE")

    def test_stale_old_dispatch_record_without_current_marker_cannot_pass_by_time_window(self) -> None:
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Old dispatch record must not pass via time window", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-stale-only-01",
            },
            headers=self._owner_headers("m1-qa-current-disp-02"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        tok = self.fake_agy.grants[att["attempt_id"]]

        # Transcript has a Hydrogen step with a FUTURE timestamp (> attempt.created_at),
        # BUT only under an OLD dispatch_id (missing current dispatch_id marker!) -> MUST NOT pass!
        self._write_transcript_records(
            "conv-qa-stale-only-01",
            [
                {"type": "SYSTEM_MESSAGE", "created_at": "2099-01-01T00:00:00Z", "content": "dispatch_id=old-previous-dispatch-999"},
                {"type": "PLANNER_RESPONSE", "created_at": "2099-01-01T00:00:05Z", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_res = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t["task_id"],
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "report_id": "rep-stale-only-01",
                "session_id": sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "should stay pending"},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_res.status_code, 202, r_res.text)
        self.assertEqual(r_res.json()["code"], "QA_EVIDENCE_PENDING")
        evs = self.hub.get(f"/api/v1/engine/tasks/{t['task_id']}", headers=self._owner_headers()).json()["events"]
        self.assertNotIn("qa.passed", [e["event_type"] for e in evs])

    def test_8770_direct_engine_reports_enforces_same_qa_dispatch_model_and_sha_checks(self) -> None:
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "8770 direct report QA gate", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-direct-8770",
            },
            headers=self._owner_headers("m1-qa-8770-direct"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        direct_headers = {"Origin": "http://127.0.0.1:8770", "X-Session-Token": self.fake_agy.grants[att["attempt_id"]]}

        # 1. Direct 8770 report with wrong commit_sha -> 409 QA_SHA_MISMATCH
        r_sha = self.hub.post(
            "/api/v1/engine/reports",
            json={
                "task_id": t["task_id"],
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "report_id": "rep-8770-sha-bad",
                "session_id": sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.base_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.base_sha},
            },
            headers=direct_headers,
        )
        self.assertEqual(r_sha.status_code, 409, r_sha.text)
        self.assertEqual(r_sha.json()["code"], "QA_SHA_MISMATCH")

        # 2. Direct 8770 report before transcript exists -> 202 PENDING_VERIFICATION (original report_id preserved)
        valid_direct_body = {
            "task_id": t["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "report_id": "rep-8770-direct-01",
            "session_id": sess["session_id"],
            "event_type": "QA_PASSED",
            "commit_sha": self.candidate_sha,
            "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha, "summary": "8770 direct QA report"},
        }
        r_pend = self.hub.post("/api/v1/engine/reports", json=valid_direct_body, headers=direct_headers)
        self.assertEqual(r_pend.status_code, 202, r_pend.text)
        self.assertEqual(r_pend.json()["code"], "QA_EVIDENCE_PENDING")

        # 3. Transcript shows Neon instead of Hydrogen for this dispatch_id -> 409 QA_MODEL_FAMILY_MISMATCH via 8770!
        self._write_transcript_records(
            "conv-qa-direct-8770",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"},
            ],
        )
        r_fam = self.hub.post("/api/v1/engine/reports", json=valid_direct_body, headers=direct_headers)
        self.assertEqual(r_fam.status_code, 409, r_fam.text)
        self.assertEqual(r_fam.json()["code"], "QA_MODEL_FAMILY_MISMATCH")

        # 4. Transcript has valid Hydrogen for this dispatch_id -> retry with SAME report_id succeeds (200 RECORDED)!
        self._write_transcript_records(
            "conv-qa-direct-8770",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_ok = self.hub.post("/api/v1/engine/reports", json=valid_direct_body, headers=direct_headers)
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["outcome"], "RECORDED")
        self.assertTrue(r_ok.json()["model_verification"]["family_matched"])
        self.assertTrue(r_ok.json()["model_verification"]["sha_matched"])
        self.assertFalse(r_ok.json()["model_verification"]["effort_deviation"])

    def test_dispatch_marker_exact_match_rejects_prefix_collision(self) -> None:
        from meowteam.v1.qa_evidence import inspect_dispatch_execution_model

        # Direct unit check: transcript contains ONLY `dispatch_id=qa-10`, never `qa-1`
        self._write_transcript_records(
            "conv-qa-prefix-01",
            [
                {"type": "SYSTEM_MESSAGE", "content": "MeowAI QA task dispatch_id=qa-10 please inspect."},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        miss = inspect_dispatch_execution_model(
            brain_dir=self.brain_dir,
            conversation_id="conv-qa-prefix-01",
            dispatch_id="qa-1",
        )
        self.assertFalse(miss["marker_found"])
        self.assertFalse(miss["evidence_found"])
        self.assertEqual(miss["observed_models"], [])

        hit = inspect_dispatch_execution_model(
            brain_dir=self.brain_dir,
            conversation_id="conv-qa-prefix-01",
            dispatch_id="qa-10",
        )
        self.assertTrue(hit["marker_found"])
        self.assertTrue(hit["evidence_found"])
        self.assertEqual(hit["primary_model"], "gemini-4-hydrogen-medium")

        # Also check stop boundary: `qa-1` followed later by `qa-10` must NOT leak `qa-10`'s models into `qa-1`
        self._write_transcript_records(
            "conv-qa-prefix-02",
            [
                {"type": "SYSTEM_MESSAGE", "content": "MeowAI QA task dispatch_id=qa-1"},
                {"type": "SYSTEM_MESSAGE", "content": "MeowAI QA task dispatch_id=qa-10"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        scoped_miss = inspect_dispatch_execution_model(
            brain_dir=self.brain_dir,
            conversation_id="conv-qa-prefix-02",
            dispatch_id="qa-1",
        )
        self.assertTrue(scoped_miss["marker_found"])
        self.assertFalse(scoped_miss["evidence_found"])
        self.assertEqual(scoped_miss["observed_models"], [])

        # End-to-end HTTP check: dispatch_id=<att_did> must NOT match transcript containing `<att_did>0`
        t = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Prefix collision QA gate", "repo_ref": "sample", "base_sha": self.candidate_sha},
            headers=self._owner_headers(),
        ).json()
        ov = self._grant_override(t["task_id"])
        d = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": t["task_id"],
                "target_commit_sha": self.candidate_sha,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov,
                "conversation_id": "conv-qa-prefix-http",
            },
            headers=self._owner_headers("m1-qa-prefix-http"),
        ).json()
        att = d["attempt"]
        sess = d["bridge_dispatch"]["session"]
        tok = self.fake_agy.grants[att["attempt_id"]]

        self._write_transcript_records(
            "conv-qa-prefix-http",
            [
                {"type": "SYSTEM_MESSAGE", "content": f"dispatch_id={att['dispatch_id']}0"},
                {"type": "PLANNER_RESPONSE", "model": "gemini-4-hydrogen-medium"},
            ],
        )
        r_coll = self.bridge.post(
            "/api/v1/bridge/report",
            json={
                "task_id": t["task_id"],
                "attempt_id": att["attempt_id"],
                "dispatch_id": att["dispatch_id"],
                "report_id": "rep-prefix-coll-01",
                "session_id": sess["session_id"],
                "event_type": "QA_PASSED",
                "commit_sha": self.candidate_sha,
                "payload": {"verdict": "PASSED", "checked_sha": self.candidate_sha},
            },
            headers={"Origin": "http://127.0.0.1:8766", "X-Session-Token": tok},
        )
        self.assertEqual(r_coll.status_code, 202, r_coll.text)
        self.assertEqual(r_coll.json()["code"], "QA_EVIDENCE_PENDING")


if __name__ == "__main__":
    unittest.main()
