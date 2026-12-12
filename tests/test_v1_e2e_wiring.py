"""S1-05 E2E wiring tests:
8770 dispatch -> isolated WorktreeManager -> 8766 L2+ session bind & dispatch
-> client commit & SUBMITTED report -> automatic LocalDeterministicVerifier -> VERIFIED (awaits Owner).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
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
OWNER_TOKEN = "s105-wiring-owner-token-" + "a" * 24


def _run_git(repo: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="MeowAI Test",
        GIT_AUTHOR_EMAIL="test@meowai.local",
        GIT_COMMITTER_NAME="MeowAI Test",
        GIT_COMMITTER_EMAIL="test@meowai.local",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


class _FakeAgentApi:
    def __init__(self, *, fail_send: bool = False) -> None:
        self.fail_send = fail_send
        self.sent: list[dict] = []

    def get_conversation_metadata(self, conversation_id: str) -> dict:
        return {"rootConversationId": conversation_id, "interactionMode": "INTERACTION_MODE_INTERACTIVE"}

    def send_message(self, conversation_id: str, content: str, *, title: str = "", as_user: bool = False) -> dict:
        if self.fail_send:
            raise EngineError(503, "UNAVAILABLE", "simulated 8766 wake failure")
        self.sent.append({"conversation_id": conversation_id, "content": content, "title": title, "as_user": as_user})
        return {"ok": True}


class S105E2EWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        # Create a real isolated Git repo with a passing offline test script
        self.repo = self.root / "sample-repo"
        self.repo.mkdir()
        _run_git(self.repo, "init")
        (self.repo / "tools").mkdir()
        (self.repo / "tools" / "test_resource_filters.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_base(self): self.assertEqual(1 + 1, 2)\n"
            "if __name__ == '__main__': unittest.main(verbosity=2)\n",
            encoding="utf-8",
        )
        _run_git(self.repo, "add", ".")
        _run_git(self.repo, "commit", "-m", "initial baseline")
        self.base_sha = _run_git(self.repo, "rev-parse", "HEAD")

        # Leave an intentional dirty file in the "user repo" to assert zero touch!
        (self.repo / "user_dirty_note.txt").write_text("do not touch\n", encoding="utf-8")

        self.v1_db = self.root / "shared_v1.sqlite3"
        self.shared_engine = V1ControlEngine(self.v1_db)
        self.addCleanup(self.shared_engine.close)
        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)

        self.agentapi = _FakeAgentApi()
        self.wt_root = self.root / "worktrees"
        self.ev_root = self.root / "evidence"
        self.repo_paths = {"meowlauncher": self.repo}

        self.neon = build_app(
            self.root / "neon-8766",
            Config(mode="bridge"),
            port=8766,
            v1_engine=self.shared_engine,
            agentapi_client=self.agentapi,
            repo_paths=self.repo_paths,
            worktrees_root=self.wt_root,
            evidence_root=self.ev_root,
        )
        cm = TestClient(self.neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        async def disp(req: httpx.Request):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.neon), base_url="http://127.0.0.1:8766"
            ) as c:
                return await c.request(
                    req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content
                )

        self.boot = self.root / "boot"
        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": self.neon.state.tokens["leader"]},
            state_dir=self.root / "hub-8770",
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

    def _login(self, code: str) -> dict[str, str]:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def test_full_wired_dispatch_worktree_bridge_report_auto_verify_stops_at_verified(self) -> None:
        self._run_dispatch("ability")

    def test_weighted_dispatch_rechecks_pool_before_delivery(self) -> None:
        self._run_dispatch("weighted")

    def _run_dispatch(self, mode) -> None:
        sess = self._login("s105-wire-otp-0001")

        # 1. Create task on 8770
        t_res = self.hub.post(
            "/api/v1/engine/tasks",
            json={
                "objective": "Add regression test inside isolated worktree",
                "repo_ref": "meowlauncher",
                "base_sha": self.base_sha,
                "verify_cmd_id": "test_resource_filters",
            },
            headers=sess,
        )
        self.assertEqual(t_res.status_code, 201, t_res.text)
        tid = t_res.json()["task_id"]

        request = {"task_id": tid, "mode": mode, "kind": "regression_test"}
        preview = self.hub.post("/api/v1/engine/team/preview", json=request, headers=sess)
        self.assertEqual(preview.status_code, 200, preview.text)
        plan = preview.json()
        self.assertEqual(plan["blockers"] + plan["runtime"], [])
        self.assertEqual((plan["model"], plan["reviewer"]), ("gemini-neon", "gemini-hydrogen"))
        self.assertFalse(self.agentapi.sent)
        selection = dict(request, revision=plan["revision"], selected_model=plan["model"],
                         selected_reviewer=plan["reviewer"])
        stale = self.hub.post("/api/v1/engine/dispatch", headers={**sess, "Idempotency-Key": "stale-preview-001"},
                              json=dict(task_id=tid, model=plan["model"], conversation_id="conv-neon-wired-001",
                                        selection=dict(selection, revision="stale")))
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(self.agentapi.sent)

        if mode == "weighted":
            self.shared_engine.set_pool_state(pool_id="gemini", availability="EXHAUSTED")
            blocked = self.hub.post("/api/v1/engine/dispatch",
                                    headers={**sess, "Idempotency-Key": "depleted-after-preview"},
                                    json=dict(task_id=tid, model=plan["model"], conversation_id="conv-neon-wired-001",
                                              selection=selection))
            self.assertEqual(blocked.status_code, 409, blocked.text)
            self.assertFalse(self.agentapi.sent)
            self.assertFalse(self.shared_engine.list_attempts())
            self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1)

        # 2. Single 8770 dispatch call creates isolated Worktree + binds L2 session + dispatches to 8766
        d_res = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-neon",
                "effort": "high",
                "conversation_id": "conv-neon-wired-001", "selection": selection,
            },
            headers={**sess, "Idempotency-Key": "s105-wire-disp-01"},
        )
        self.assertEqual(d_res.status_code, 201, d_res.text)
        d_data = d_res.json()
        att = d_data["attempt"]
        aid = att["attempt_id"]
        wt_path = Path(att["workspace_path"])
        self.assertTrue(wt_path.is_dir())
        self.assertTrue(d_data["worktree"]["detached"])
        self.assertEqual(d_data["bridge_dispatch"]["dispatch"]["status"], "ACCEPTED")
        self.assertEqual(d_data["bridge_dispatch"]["session"]["trust_level"], "L2")
        self.assertEqual(len(self.agentapi.sent), 1)
        self.assertIn(str(wt_path), self.agentapi.sent[0]["content"])
        self.assertIn("session_token_file=", self.agentapi.sent[0]["content"])
        self.assertNotIn(d_data["bridge_dispatch"]["session_token"], self.agentapi.sent[0]["content"])

        # 3. Client edits & commits strictly inside the assigned isolated Worktree
        (wt_path / "tools" / "test_resource_filters.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_base(self): self.assertEqual(1 + 1, 2)\n"
            "    def test_extra(self): self.assertEqual(2 + 2, 4)\n"
            "if __name__ == '__main__': unittest.main(verbosity=2)\n",
            encoding="utf-8",
        )
        _run_git(wt_path, "add", "tools/test_resource_filters.py")
        _run_git(wt_path, "commit", "-m", "add extra offline test")
        commit_sha = _run_git(wt_path, "rev-parse", "HEAD")

        # 4. Client posts SUBMITTED report to 8766 -> Verifier runs AUTOMATICALLY on same attempt!
        neon_client = TestClient(self.neon, base_url="http://127.0.0.1:8766")
        rep_body = {
            "task_id": tid,
            "attempt_id": aid,
            "dispatch_id": att["dispatch_id"],
            "report_id": "rep-auto-ver-001",
            "session_id": d_data["bridge_dispatch"]["session"]["session_id"],
            "event_type": "SUBMITTED",
            "commit_sha": commit_sha,
            "payload": {"summary": "added test_extra"},
        }
        rep_hdr = {
            "Origin": "http://127.0.0.1:8766",
            "X-Session-Token": d_data["bridge_dispatch"]["session_token"],
        }
        r1 = neon_client.post("/api/v1/bridge/report", json=rep_body, headers=rep_hdr)
        self.assertEqual(r1.status_code, 200, r1.text)
        r1_data = r1.json()
        self.assertEqual(r1_data["status"], "RECORDED")
        self.assertIn("verification", r1_data)
        self.assertEqual(r1_data["verification"]["exit_code"], 0)
        self.assertEqual(r1_data["verification"]["task_status"], "VERIFIED")
        self.assertTrue(Path(r1_data["verification"]["evidence_ref"]).is_file())
        self.assertTrue(Path(r1_data["verification"]["log_path"]).is_file())

        # Duplicate replay returns DUPLICATE and does NOT re-run Verifier
        r2 = neon_client.post("/api/v1/bridge/report", json=rep_body, headers=rep_hdr)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "DUPLICATE")
        self.assertNotIn("verification", r2.json())

        # 5. Inspect task on 8770: same attempt has worktree, L2 session, submitted report, commit_sha, verification log, status=VERIFIED (NOT MERGED)
        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=sess).json()
        self.assertEqual(detail["task"]["status"], "VERIFIED")
        self.assertEqual(detail["task"]["verified_attempt_id"], aid)
        self.assertEqual(detail["task"]["verified_commit_sha"], commit_sha)
        ev_types = [e["event_type"] for e in detail["events"] if e.get("attempt_id") == aid]
        for required_ev in ("attempt.worktree_prepared", "attempt.session_attached", "client.submitted", "verification.passed"):
            self.assertIn(required_ev, ev_types)

        # Original user repo remained untouched (only our initial user_dirty_note.txt)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), "?? user_dirty_note.txt")

    def test_failed_bridge_dispatch_cleans_up_worktree_and_releases_slot(self) -> None:
        sess = self._login("s105-wire-otp-0002")
        self.agentapi.fail_send = True

        tid = self.hub.post(
            "/api/v1/engine/tasks",
            json={
                "objective": "Bridge failure rollback check",
                "repo_ref": "meowlauncher",
                "base_sha": self.base_sha,
                "verify_cmd_id": "test_resource_filters",
            },
            headers=sess,
        ).json()["task_id"]

        res = self.hub.post(
            "/api/v1/engine/dispatch",
            json={
                "task_id": tid,
                "model": "gemini-neon",
                "effort": "high",
                "conversation_id": "conv-neon-fail-001",
            },
            headers={**sess, "Idempotency-Key": "s105-wire-fail-01"},
        )
        self.assertEqual(res.status_code, 503)

        # Slot must be released (0/1) and task must remain OPEN with no active_attempt_id
        pool = self.hub.get("/api/v1/engine/pools/gemini", headers=sess).json()
        self.assertEqual(pool["in_use_slots"], 0)
        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=sess).json()
        self.assertEqual(detail["task"]["status"], "OPEN")
        self.assertIsNone(detail["task"]["active_attempt_id"])
        self.assertEqual(detail["attempts"][0]["status"], "FAILED")
        # Prepared worktree was cleaned up
        wt_path = detail["attempts"][0]["workspace_path"]
        self.assertFalse(Path(wt_path).exists())


if __name__ == "__main__":
    unittest.main()
