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
    def __init__(self, *, fail_conv: str = "") -> None:
        self.fail_conv = fail_conv
        self.sent: list[dict] = []

    def get_conversation_metadata(self, conversation_id: str) -> dict:
        if conversation_id == self.fail_conv:
            raise EngineError(503, "UNAVAILABLE", "Hydrogen conversation unreachable")
        return {
            "rootConversationId": conversation_id,
            "interactionMode": "INTERACTION_MODE_INTERACTIVE",
            "workspaceUris": ["file:///workspace"],
        }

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
        self.shared_engine = V1ControlEngine(self.v1_db)
        self.addCleanup(self.shared_engine.close)
        self.fake_agy = _FakeAntigravityApi(fail_conv="conv-hydrogen-offline")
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
        neon_tok = d_neon.json()["bridge_dispatch"]["session_token"]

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

        # 3. Dispatch independent Hydrogen QA review on candidate_sha using Owner audit override
        ov_qa = self._grant_override(tid)
        d_qa = self.hub.post(
            "/api/v1/engine/qa/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-hydrogen",
                "effort": "medium",
                "override_id": ov_qa,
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
        self.assertEqual(qa_sess["trust_level"], "L2")
        self.assertIsNone(qa_sess["verified_model"])
        self.assertIsNone(qa_sess["verified_effort"])

        # Confirm Hydrogen received a strictly read-only prompt with target_commit_sha & session_token_file
        qa_msg = self.fake_agy.sent[-1]
        self.assertEqual(qa_msg["conversation_id"], "conv-hydrogen-qa-01")
        self.assertIn("mode=qa_readonly", qa_msg["content"])
        self.assertIn("STRICTLY READ-ONLY", qa_msg["content"])
        self.assertIn(f"target_commit_sha={self.candidate_sha}", qa_msg["content"])
        self.assertIn("session_token_file=", qa_msg["content"])

        # Worktree was checked out cleanly at candidate_sha
        qa_wt = Path(qa_body["worktree"]["worktree_path"])
        head_sha = subprocess.run(["git", "-C", str(qa_wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head_sha, self.candidate_sha)

        # Hydrogen reads X-Session-Token from its private session_token_file and cannot forge VERIFIED
        tok_file = self.wt_root / "session-tokens" / f"{qa_att['attempt_id']}.token"
        qa_tok = tok_file.read_text(encoding="utf-8").strip()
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


if __name__ == "__main__":
    unittest.main()
