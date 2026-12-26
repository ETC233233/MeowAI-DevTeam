"""S1-05 E2E wiring tests:
8770 dispatch -> isolated WorktreeManager -> 8766 L2+ session bind & dispatch
-> client commit & SUBMITTED report -> automatic LocalDeterministicVerifier -> VERIFIED (awaits Owner).
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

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
        GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
        GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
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

        self.grants = {}  # Only this injected, offline host sees credentials.

    def deliver_report_grant(self, *, token, attempt_id, **binding):
        if attempt_id in self.grants:
            raise AssertionError("duplicate private delivery")
        self.grants[attempt_id] = token
        return True

    def get_conversation_metadata(self, conversation_id: str) -> dict:
        qa = conversation_id == "conv-offline-qa"
        return dict(rootConversationId=conversation_id, verifiedEffort="medium" if qa else "high",
                    verifiedModel="gemini-4-hydrogen-medium" if qa else "gemini-4-neon-high")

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
        self.brain_dir = self.root / "fixture-brain"
        self.agentapi = _FakeAgentApi()
        self._start_services()
        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)

    def _start_services(self):
        self.services = ExitStack()
        self.addCleanup(self.services.close)
        self.shared_engine = V1ControlEngine(self.v1_db, agy_brain_dir=self.brain_dir)
        self.services.callback(self.shared_engine.close)
        self.wt_root = self.root / "worktrees"
        self.ev_root = self.root / "evidence"
        self.repo_paths = {"meowlauncher": self.repo, "offline-fixture": self.repo}

        self.neon = build_app(
            self.root / "neon-8766",
            Config(mode="bridge"),
            port=8766,
            v1_engine=self.shared_engine,
            brain_dir=self.brain_dir,
            agentapi_client=self.agentapi,
            repo_paths=self.repo_paths,
            worktrees_root=self.wt_root,
            evidence_root=self.ev_root,
        )
        self.bridge = self.services.enter_context(TestClient(self.neon, base_url="http://127.0.0.1:8766"))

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
            cockpit_brain_dir=self.brain_dir,
            collector_secret=b"offline-test-collector-key-only-not-live",
            repo_paths=self.repo_paths,
            worktrees_root=self.wt_root,
            evidence_root=self.ev_root,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.services.callback(self.hub.close)
        # Match the real lifespan: a restart must release the broker journal lock.
        for attr in ("gate", "org", "v1_engine", "desktop_fusion"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.services.callback(obj.close)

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

        # 2. Single 8770 dispatch call creates isolated Worktree + binds L3 session + dispatches to 8766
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
        self.assertEqual(d_data["bridge_dispatch"]["session"]["trust_level"], "L3")
        self.assertEqual(len(self.agentapi.sent), 1)
        self.assertIn(str(wt_path), self.agentapi.sent[0]["content"])
        self.assertNotIn("session_token_file=", self.agentapi.sent[0]["content"])
        self.assertNotIn(self.agentapi.grants[aid], self.agentapi.sent[0]["content"])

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
            "X-Session-Token": self.agentapi.grants[aid],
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

    def _post(self, route, body, status=200, key=None):
        headers = {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}
        if key:
            headers["Idempotency-Key"] = key
        response = self.hub.post("/api/v1/engine/" + route, headers=headers, json=body)
        self.assertEqual(response.status_code, status, route + ": " + str(response.json().get("code")))
        return response.json()

    def _fixture_task(self):
        task = self._post("tasks", dict(objective="result.txt must contain green", repo_ref="offline-fixture",
                                        base_sha=self.base_sha, verify_cmd_id="test_resource_filters"), 201)
        self.tid = task["task_id"]
        self.plan_req = dict(task_id=self.tid, mode="weighted", kind="regression_test")

    def _preview(self, **opts):
        return self._post("team/preview", dict(self.plan_req, **opts))

    def _selection(self, plan):
        self.assertFalse(plan["blockers"] + plan["runtime"])
        return dict(self.plan_req, selected_model=plan["model"], selected_reviewer=plan["reviewer"],
                    revision=plan["revision"])

    @contextmanager
    def _reserve_roster(self):
        # Additional candidates exist ONLY in the preview registry, never on the test bridge.
        reg = self.hub_app.state.v1_engine.profiles
        profiles = {mid: replace(reg.get(template), model_id=mid, pool="fixture-reserve")
                    for mid, template in (("reserve-dev", "gemini-neon"), ("reserve-qa", "gemini-hydrogen"))}
        self.shared_engine.set_pool_state(pool_id="fixture-reserve", availability="AVAILABLE")
        with ExitStack() as stack:
            stack.enter_context(patch.dict(reg._profiles, profiles))
            stack.enter_context(patch.object(reg, "active_route_models", reg.active_route_models + tuple(profiles)))
            stack.enter_context(patch.object(reg, "qa_route_models", reg.qa_route_models + ("reserve-qa",)))
            yield

    def _dispatch(self, key, *, sha=None, replay=False):
        body = dict(task_id=self.tid, model="gemini-hydrogen" if sha else "gemini-neon",
                    effort="medium" if sha else "high",
                    conversation_id="conv-offline-qa" if sha else "conv-offline-dev")
        if sha:
            body["target_commit_sha"] = sha
        if not replay:
            body["selection"] = self._selection(self._preview())
        return self._post("qa/dispatch" if sha else "dispatch", body, 200 if replay else 201, key)

    def _report(self, data, event, sha, *, status=200, token=None, direct=False):
        attempt, bridge = data["attempt"], data["bridge_dispatch"]
        payload = {"summary": "offline fixture: " + event}
        if event.startswith("QA_"):
            payload.update(checked_sha=sha, verdict=event[3:])
            if event == "QA_FAILED":
                payload.update(failure_kind="candidate", findings=["fixture must be green"])
        body = dict(task_id=self.tid, attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                    session_id=bridge["session"]["session_id"], report_id="report-" + attempt["dispatch_id"],
                    event_type=event, commit_sha=sha, payload=payload)
        if direct:
            return self._post("reports", body, status)
        headers = {"Origin": "http://127.0.0.1:8766", "X-Session-Token": token or self.agentapi.grants[attempt["attempt_id"]]}
        report = self.bridge.post("/api/v1/bridge/report", headers=headers, json=body)
        self.assertEqual(report.status_code, status, str(report.json().get("code")))
        return report.json()

    def _candidate(self, key, value):
        dev = self._dispatch(key)
        work = Path(dev["attempt"]["workspace_path"])
        (work / "result.txt").write_text(value, encoding="utf8")
        _run_git(work, "add", "result.txt")
        _run_git(work, "commit", "-m", "fixture: " + value)
        sha = _run_git(work, "rev-parse", "HEAD")
        self._builder_observation(dev)
        report = self._report(dev, "SUBMITTED", sha)
        self.assertEqual(report["verification"]["task_status"], "VERIFIED")
        self.assertTrue(Path(report["verification"]["evidence_ref"]).is_file())
        self.assertEqual(self._report(dev, "SUBMITTED", sha)["status"], "DUPLICATE")
        return dev, sha

    def _constraints(self):
        return self.shared_engine.review_constraints(self.shared_engine.get_task(self.tid))

    def _approval_denied(self, code, actor="owner"):
        task = self.shared_engine.get_task(self.tid)
        sha = task["verified_commit_sha"] or self.base_sha
        with self.assertRaises(EngineError) as err:
            self.shared_engine.approve_merge(actor=actor, task_id=self.tid, attempt_id=task["verified_attempt_id"],
                                             commit_sha=sha, evidence_ref=task["verified_evidence_ref"], merged_sha=sha)
        self.assertEqual(err.exception.code, code)

    def _review(self, key, dev, sha, verdict):
        qa = self._dispatch(key, sha=sha)
        self.assertNotEqual(qa["attempt"]["model_id"], dev["attempt"]["model_id"])
        for field in ("session_id", "external_session_ref"):
            self.assertNotEqual(qa["bridge_dispatch"]["session"][field], dev["bridge_dispatch"]["session"][field])
        work = Path(qa["attempt"]["workspace_path"])
        self.assertNotEqual(work, Path(dev["attempt"]["workspace_path"]))
        self.assertEqual(_run_git(work, "rev-parse", "HEAD"), sha)
        self.assertEqual(_run_git(work, "status", "--porcelain"), "")
        event = "QA_PASSED" if _run_git(work, "show", "HEAD:result.txt") == "green" else "QA_FAILED"
        self.assertEqual(event, verdict)
        self._approval_denied("ATTEMPT_IN_FLIGHT")
        self._report(qa, "SUBMITTED", sha, status=403)
        self._report(qa, event, self.base_sha, status=409)
        self._report(qa, event, sha, status=401, token=self.agentapi.grants[dev["attempt"]["attempt_id"]])
        self._report(qa, event, sha, status=202)  # not evidence until the dispatch-scoped record exists
        self.assertFalse(self._constraints()["rejected"] or self._constraints()["passed"])
        log = self.brain_dir / "conv-offline-qa" / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf8") as stream:
            for record in (dict(type="SYSTEM_MESSAGE", content="dispatch_id=" + qa["attempt"]["dispatch_id"]),
                           dict(type="PLANNER_RESPONSE", model="gemini-4-hydrogen-medium")):
                stream.write(json.dumps(record) + "\n")
        self._report(qa, event, sha, status=403, direct=True)  # control bearer is not a QA session
        self.assertEqual(self._report(qa, event, sha)["status"], "RECORDED")
        self.assertEqual(self._report(qa, event, sha)["status"], "DUPLICATE")
        return qa

    def _builder_observation(self, dev, model="gemini-4-neon-high"):
        log = self.brain_dir / "conv-offline-dev" / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf8") as stream:
            for record in (dict(type="SYSTEM_MESSAGE", content="dispatch_id=" + dev["attempt"]["dispatch_id"]),
                           dict(type="PLANNER_RESPONSE", model=model)):
                stream.write(json.dumps(record) + "\n")

    def test_builder_actual_model_must_not_be_the_reviewer_with_different_session(self):
        self._fixture_task()
        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        dev, sha = self._candidate("bad-actual-builder", "green")
        self._builder_observation(dev, "gemini-4-hydrogen-medium")
        qa = self._dispatch("same-model-different-session", sha=sha)
        log = self.brain_dir / "conv-offline-qa" / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps(dict(type="SYSTEM_MESSAGE", content="dispatch_id=" + qa["attempt"]["dispatch_id"]))
                       + "\n" + json.dumps(dict(type="PLANNER_RESPONSE", model="gemini-4-hydrogen-medium")) + "\n")
        res = self._report(qa, "QA_PASSED", sha, status=403)
        self.assertEqual(res["code"], "SELF_REVIEW_FORBIDDEN")
        self.assertFalse(self._constraints()["passed"])

    def test_builder_plan_or_user_label_without_real_execution_is_not_independent_qa(self):
        self._fixture_task()
        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        with patch.object(self, "_builder_observation"):
            dev, sha = self._candidate("not-observed-builder", "green")
        path = self.brain_dir / "conv-offline-dev" / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(type="SYSTEM_MESSAGE", content="dispatch_id=" + dev["attempt"]["dispatch_id"]))
                        + "\n" + json.dumps(dict(type="USER_INPUT", model="gemini-4-neon-high")) + "\n")
        qa = self._dispatch("review-unobserved-builder", sha=sha)
        log = self.brain_dir / "conv-offline-qa" / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps(dict(type="SYSTEM_MESSAGE", content="dispatch_id=" + qa["attempt"]["dispatch_id"]))
                       + "\n" + json.dumps(dict(type="PLANNER_RESPONSE", model="gemini-4-hydrogen-medium")) + "\n")
        res = self._report(qa, "QA_PASSED", sha, status=409)
        self.assertEqual(res["code"], "EXECUTOR_EVIDENCE_MISMATCH")
        self.assertFalse(self._constraints()["passed"])
        # The same idempotent report can succeed once the real dispatch evidence arrives.
        self._builder_observation(dev)
        self.assertEqual(self._report(qa, "QA_PASSED", sha)["status"], "RECORDED")
        self.assertTrue(self._constraints()["passed"])

    def test_shared_pool_and_rework_loop(self):
        self._fixture_task()
        initial = self._preview()
        self.assertEqual((initial["model"], initial["reviewer"]), ("gemini-neon", "gemini-hydrogen"))
        self.shared_engine.set_pool_state(pool_id="gemini", availability="EXHAUSTED")
        paused = self._preview()
        self.assertTrue(paused["blockers"])
        self.assertFalse(paused["model"] or paused["reviewer"])
        for role in ("execute", "qa"):
            for row in paused["roster"]["queues"][role]:
                if row["id"] in ("gemini-neon", "gemini-hydrogen"):
                    self.assertIn("额度未就绪", row["skip"])
        self._post("dispatch", dict(task_id=self.tid, model=initial["model"], conversation_id="conv-offline-dev",
                                    selection=self._selection(initial)), 409, "offline-stale")
        with self._reserve_roster():
            alternate = self._preview()
            self.assertFalse(alternate["blockers"])
            self.assertEqual((alternate["model"], alternate["reviewer"]), ("reserve-dev", "reserve-qa"))
            no_qa = self._preview(weights={"reserve-qa": dict(leader=0, execute=100, qa=0)})
            self.assertTrue(no_qa["blockers"])
            self.assertFalse(no_qa["model"] or no_qa["reviewer"])
        self.assertFalse(self.shared_engine.list_attempts() or self.agentapi.sent)

        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        first, red = self._candidate("offline-dev-01", "red")
        self._post("qa/dispatch", dict(task_id=self.tid, model="gemini-hydrogen", target_commit_sha=red,
                                       conversation_id="conv-offline-dev"), 403, "offline-self")
        self._review("offline-qa-01", first, red, "QA_FAILED")
        self.assertEqual(self.shared_engine.get_task(self.tid)["status"], "OPEN")
        self._approval_denied("TASK_NOT_VERIFIED")
        self._post("qa/dispatch", dict(task_id=self.tid, model="gemini-hydrogen", target_commit_sha=red,
                                       conversation_id="conv-offline-qa"), 409, "offline-repeat")
        reopen = "tasks/" + self.tid + "/reopen"
        reason = dict(reason="stale Owner fallback", attempt_id=first["attempt"]["attempt_id"], commit_sha=red)
        self.services.close()
        self._start_services()
        self._post(reopen, reason, 409)
        self.assertEqual(self._dispatch("offline-dev-01", replay=True)["outcome"], "ALREADY_ACCEPTED")
        self.assertEqual(len(self.agentapi.sent), 2)
        self.assertEqual(self._constraints()["executor"], "gemini-neon")
        self.assertTrue(self._preview(weights={"gemini-neon": dict(leader=0, execute=0, qa=0)})["blockers"])
        with self.assertRaises(EngineError) as err:
            self.shared_engine.dispatch_attempt(actor="owner", task_id=self.tid,
                                                dispatch_id="offline-other-model", model="gemini-hydrogen")
        self.assertEqual(err.exception.code, "REWORK_EXECUTOR_MISMATCH")

        second, green = self._candidate("offline-dev-02", "green")
        self.assertNotEqual(red, green)
        self.assertNotEqual(first["attempt"]["attempt_id"], second["attempt"]["attempt_id"])
        self.assertEqual(first["attempt"]["model_id"], second["attempt"]["model_id"])
        self.assertEqual(first["bridge_dispatch"]["session"]["external_session_ref"],
                         second["bridge_dispatch"]["session"]["external_session_ref"])
        self._post("qa/dispatch", dict(task_id=self.tid, model="gemini-hydrogen", target_commit_sha=red,
                                       conversation_id="conv-offline-qa"), 409, "offline-stale-review")
        self._approval_denied("QA_REQUIRED")
        self._review("offline-qa-02", second, green, "QA_PASSED")
        self.services.close()
        self._start_services()
        self.assertEqual(self._dispatch("offline-qa-02", sha=green, replay=True)["outcome"], "ALREADY_ACCEPTED")
        self._post(reopen, reason, 409)  # replay after a new candidate must NOT invalidate it
        self.assertTrue(self._constraints()["passed"])
        self.assertFalse(self._constraints()["rejected"])
        self._approval_denied("AUTH_FAILED", actor="leader")
        task = self.shared_engine.get_task(self.tid)
        self.assertEqual((task["status"], task["verified_commit_sha"]), ("VERIFIED", green))
        self.assertIsNone(task["active_attempt_id"])
        attempts = self.shared_engine.list_attempts(task_id=self.tid)
        self.assertEqual(len(attempts), 4)
        self.assertEqual(len({a["dispatch_id"] for a in attempts}), 4)
        self.assertEqual(len(self.agentapi.sent), 4)
        events = [e["event_type"] for e in self.shared_engine.list_events(task_id=self.tid)]
        for event, expected in (("task.reopened", 1), ("qa.failed", 1), ("qa.passed", 1),
                                ("attempt.dispatched", 2), ("qa.dispatched", 2)):
            self.assertEqual(events.count(event), expected, event)
        self.assertEqual(_run_git(self.repo, "status", "--porcelain"), "?? user_dirty_note.txt")
        for attempt in sorted(attempts, key=lambda row: row["dispatch_id"]):
            print("OFFLINE:", *(f"{k}={attempt[k]}" for k in (
                "task_id", "attempt_id", "dispatch_id", "session_id", "model_id", "status", "commit_sha"
            )))
        print(f"OFFLINE: task={self.tid} QA_FAILED={red} AUTO_RETURN=1 MANUAL_DISPATCH=1 QA_PASSED={green} "
              "attempts=4 dispatches=4 status=VERIFIED real_suppliers=0")

    def _bound_body(self, data):
        att = data["attempt"]
        return {k: att[k] for k in ("task_id", "session_id", "dispatch_id", "attempt_id")}

    def _hub_writer(self, data, body, expected=200, *, params=False, token=None):
        headers = {"Origin": ORIGIN, "X-Session-Token": token or self.agentapi.grants[data["attempt"]["attempt_id"]]}
        route = "reports"
        if params:
            route = "attempts/" + body["attempt_id"] + "/param-evidence"
            body = {k: v for k, v in body.items() if k != "attempt_id"}
        r = self.hub.post("/api/v1/engine/" + route, headers=headers, json=body)
        self.assertEqual(r.status_code, expected, r.json().get("code"))
        return r.json()

    def test_writer_binding_both_ingresses_and_lease(self):
        self._fixture_task()
        dev = self._dispatch("p7-binding-01")
        bound = self._bound_body(dev)
        token = self.agentapi.grants[bound["attempt_id"]]
        progress = dict(bound, report_id="progress-01", event_type="PROGRESS")
        params = dict(bound, observed_model="gemini-4-neon-high", observed_effort="high")
        path = "attempts/" + bound["attempt_id"] + "/param-evidence"
        for data, route in [(progress, "reports"), (dict(params), path)]:
            for bearer in (OWNER_TOKEN, "fixture-unrelated", self.neon.state.tokens["leader"], "fixture-ordinary-mcp"):
                r = self.hub.post("/api/v1/engine/" + route, headers={"Origin": ORIGIN, "Authorization": "Bearer " + bearer},
                                  json=data)
                self.assertEqual(r.status_code, 403)
            for key in bound:
                with self.subTest(route=route, field=key):
                    self._hub_writer(dev, dict(data, **{key: "fixture-other"}), 401, params=route == path)
            self._hub_writer(dev, data, 401, params=route == path, token="wrong-fixture")
        for event in ("VERIFIED", "MERGED"):
            self._hub_writer(dev, dict(progress, event_type=event), 403)
        self._hub_writer(dev, dict(progress, payload={"writer": {"member": "fixture"}}), 422)
        self._hub_writer(dev, dict(progress, payload={"summary": token}), 422)
        self.assertEqual(self._hub_writer(dev, params, params=True)["attempt"]["param_verification_status"], "MATCHED")
        self.assertEqual(self._hub_writer(dev, progress)["outcome"], "RECORDED")
        twin = self.bridge.post("/api/v1/bridge/report", json=progress, headers={
            "Origin": "http://127.0.0.1:8766", "X-Session-Token": token})
        self.assertEqual(twin.json()["status"], "DUPLICATE")
        self._hub_writer(dev, dict(progress, payload={"summary": "not the same"}), 409)
        detail = self.hub.get("/api/v1/engine/tasks/" + self.tid, headers={
            "Origin": ORIGIN, "Authorization": "Bearer " + OWNER_TOKEN}).json()
        for rendered in (dev, detail, self.agentapi.sent):
            self.assertFalse(token in json.dumps(rendered) or "session_token_hash" in json.dumps(rendered))
        for name in ("client.progress", "attempt.params_verified"):
            event, = [e for e in detail["events"] if e["event_type"] == name]
            self.assertEqual(event["source"], "antigravity-8766")
            self.assertEqual(event["payload_summary"]["writer"],
                             dict(member="gemini-neon", client="antigravity-8766", session_id=bound["session_id"]))
        engine = self.hub_app.state.v1_engine
        with patch.object(engine, "_clock", return_value=time.time() + 301):
            self._hub_writer(dev, dict(progress, report_id="expired-lease"), 409)
            self._hub_writer(dev, params, 409, params=True)
        with patch.object(engine, "_clock", return_value=time.time() + 1801):
            self._hub_writer(dev, progress, 401)
            self._hub_writer(dev, params, 401, params=True)
        engine.mark_session_lost(session_id=bound["session_id"], reason="fixture lost")
        self._hub_writer(dev, progress, 401)
        self._hub_writer(dev, params, 401, params=True)
        session = self._login("p7-leader-fixture-001")
        self.assertEqual(self.hub.post("/api/v1/engine/reports", json=progress, headers=session).status_code, 403)

    def _hub_rejection(self, *, exhaust=False):
        self._fixture_task()
        dev, red = self._candidate("p7-dev-01", "red")
        self._approval_denied("QA_REQUIRED")
        qa = self._dispatch("p7-review-01", sha=red)
        att = qa["attempt"]
        log = self.brain_dir / "conv-offline-qa" / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("w", encoding="utf8") as stream:
            for record in (dict(type="SYSTEM_MESSAGE", content="dispatch_id=" + att["dispatch_id"]),
                           dict(type="PLANNER_RESPONSE", model="gemini-4-hydrogen-medium")):
                stream.write(json.dumps(record) + "\n")
        verdict = dict(verdict="FAILED", checked_sha=red, failure_kind="candidate", findings=["result is red"])
        body = dict(self._bound_body(qa), report_id="reject-once", event_type="QA_FAILED", commit_sha=red, payload=verdict)
        for change in ({"failure_kind": "infrastructure"}, {"verdict": "UNKNOWN"}, {"findings": []}):
            res = self._hub_writer(qa, dict(body, payload=dict(verdict, **change)), 409)
            self.assertEqual(res["code"], "QA_INCONCLUSIVE")
        self._hub_writer(qa, body, 401, token=self.agentapi.grants[dev["attempt"]["attempt_id"]])
        self.assertEqual(len(self.agentapi.sent), 2)
        # A changed checkout must not be allowed to approve or reject the original SHA.
        with patch.object(self.hub_app.state.v1_orchestrator.worktree_manager, "review_matches", return_value=False):
            self.assertEqual(self._hub_writer(qa, body, 409)["code"], "QA_CHECKOUT_MISMATCH")
        if exhaust:
            self.shared_engine.set_pool_state(pool_id="gemini", availability="EXHAUSTED")
        response = self._hub_writer(qa, body)
        self.assertEqual(response["returned"]["invalidated_commit_sha"], red)
        self.assertEqual(response["returned"]["rework_executor"], dev["attempt"]["model_id"])
        self.assertEqual(self._hub_writer(qa, body)["outcome"], "DUPLICATE")
        self.services.close()
        self._start_services()
        self.assertEqual(self._hub_writer(qa, body)["outcome"], "DUPLICATE")
        return dev, red, qa, body, response["rework"]

    def test_rejected_current_sha_exhausted_pauses_no_retry_on_reset(self):
        _, _, qa, body, outcome = self._hub_rejection(exhaust=True)
        self.assertEqual(outcome["status"], "PAUSED")
        self.shared_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        self.assertEqual(self._hub_writer(qa, body)["outcome"], "DUPLICATE")
        self.assertEqual(len(self.agentapi.sent), 2)
        self.assertEqual(len(self.shared_engine.list_attempts(task_id=self.tid)), 2)
        task = self.shared_engine.get_task(self.tid)
        self.assertEqual(task["status"], "OPEN")
        self.assertIsNone(task["active_attempt_id"])
        self.assertIsNone(task["verified_commit_sha"])

    def test_hub_same_sha_rejection_returns_once_original_executor_then_owner_only(self):
        first, red, qa, body, outcome = self._hub_rejection()
        self.assertEqual(outcome["status"], "ACCEPTED", outcome)
        self.assertEqual(len(self.agentapi.sent), 3)
        att = self.shared_engine.get_attempt(outcome["attempt_id"])
        self.assertNotEqual(att["attempt_id"], first["attempt"]["attempt_id"])
        self.assertEqual(att["model_id"], first["attempt"]["model_id"])
        self.assertEqual(att["dispatch_id"], "rework-" + qa["attempt"]["attempt_id"])
        self.assertEqual(self.agentapi.sent[0]["conversation_id"], self.agentapi.sent[2]["conversation_id"])
        self.assertIn(red, self.agentapi.sent[2]["content"])
        self.assertIn("result is red", self.agentapi.sent[2]["content"])
        work = Path(att["workspace_path"])
        self.assertEqual(_run_git(work, "rev-parse", "HEAD"), red)
        dev = dict(attempt=att, bridge_dispatch=dict(session=dict(session_id=att["session_id"])))
        self._report(dev, "SUBMITTED", red, status=409)
        (work / "result.txt").write_text("green", encoding="utf8")
        _run_git(work, "add", "result.txt")
        _run_git(work, "commit", "-m", "fixture: green after automatic return")
        green = _run_git(work, "rev-parse", "HEAD")
        self.assertNotEqual(red, green)
        self._builder_observation(dev)
        self.assertEqual(self._report(dev, "SUBMITTED", green)["verification"]["task_status"], "VERIFIED")
        self._approval_denied("QA_REQUIRED")
        dev["bridge_dispatch"]["session"]["external_session_ref"] = self.agentapi.sent[2]["conversation_id"]
        self._review("p7-review-02", dev, green, "QA_PASSED")
        self._approval_denied("AUTH_FAILED", actor="leader")
        self.assertEqual(self._hub_writer(qa, body)["outcome"], "DUPLICATE")
        self.assertEqual(len(self.agentapi.sent), 4)
        task = self.shared_engine.get_task(self.tid)
        self.assertEqual((task["status"], task["verified_commit_sha"]), ("VERIFIED", green))
        self.assertFalse(self.shared_engine.list_approvals(task_id=self.tid))
        events = [ev["event_type"] for ev in self.shared_engine.list_events(task_id=self.tid)]
        self.assertEqual(events.count("task.reopened"), 1)
        self.assertEqual(events.count("attempt.dispatched"), 2)
        self.assertEqual(events.count("qa.dispatched"), 2)
        print(f"OFFLINE HUB {self.tid} red={red} green={green} auto_returns=1 sends=4 approvals=0 live=0")
        # Only the test database records the Owner decision. No Git merge.
        approved = self._post("tasks/" + self.tid + "/approve-merge", dict(
            attempt_id=att["attempt_id"], commit_sha=green,
            evidence_ref=task["verified_evidence_ref"], merged_sha=green, reason="offline owner"))
        self.assertEqual(approved["status"], "MERGED")
        self.assertEqual(_run_git(self.repo, "rev-parse", "HEAD"), self.base_sha)

    def test_same_preview_retry_after_restart_does_not_wake_a_second_worker(self):
        self._fixture_task()
        body = dict(task_id=self.tid, model="gemini-neon", effort="high",
                    conversation_id="conv-offline-dev", selection=self._selection(self._preview()))
        key = "replay-start-01"
        first = self._post("dispatch", body, 201, key)
        self.assertEqual(len(self.agentapi.sent), 1)
        self.services.close()
        self._start_services()
        self.shared_engine.set_pool_state(pool_id="gemini", availability="EXHAUSTED")
        with patch.object(self.hub_app.state.v1_engine, "refresh_for_dispatch") as refresh:
            replay = self._post("dispatch", body, 200, key)
            self.assertEqual(replay["attempt"]["attempt_id"], first["attempt"]["attempt_id"])
            self.assertEqual(replay["outcome"], "ALREADY_ACCEPTED")
            for changed in ({"conversation_id":"other"}, {"lease_seconds": 600},
                            {"selection":dict(body["selection"], kind="integration")}):
                conflict = self._post("dispatch", {**body, **changed}, 409, key)
                self.assertEqual(conflict["code"], "IDEMPOTENCY_CONFLICT")
            refresh.assert_not_called()
        self.assertEqual(len(self.shared_engine.list_attempts(task_id=self.tid)), 1)
        self.assertEqual(len(self.agentapi.sent), 1)

    def test_qa_replay_recovers_original_target_without_renewing_the_lease(self):
        self._fixture_task()
        _, sha = self._candidate("replay-execute", "green")
        body = dict(task_id=self.tid, model="gemini-hydrogen", effort="medium",
                    target_commit_sha=sha, conversation_id="conv-offline-qa",
                    selection=self._selection(self._preview()))
        key = "replay-qa-01"
        first = self._post("qa/dispatch", body, 201, key)
        replay = self._post("qa/dispatch", body, 200, key)
        self.assertEqual(replay["outcome"], "ALREADY_ACCEPTED")
        self.assertEqual(replay["target_commit_sha"], sha)
        for k in ("attempt_id", "lease_expires_at", "session_id"):
            self.assertEqual(replay["attempt"][k], first["attempt"][k])
        for changed in ({"target_commit_sha":self.base_sha}, {"conversation_id":"other"}):
            conflict = self._post("qa/dispatch", {**body, **changed}, 409, key)
            self.assertEqual(conflict["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(self.agentapi.sent), 2)

    def test_ambiguous_start_freezes_reserve_selection_even_after_restart(self):
        self._fixture_task()
        attempt = self.shared_engine.dispatch_attempt(actor="owner", task_id=self.tid,
                                                       dispatch_id="offline-uncertain")["attempt"]
        self.shared_engine.hold_uncertain_dispatch(attempt_id=attempt["attempt_id"],
                                                   dispatch_id=attempt["dispatch_id"], source="offline")
        self.services.close()
        self._start_services()
        self.shared_engine.set_pool_state(pool_id="gemini", availability="EXHAUSTED")
        with self._reserve_roster():
            plan = self._preview()
            self.assertTrue(plan["blockers"])
            self.assertFalse(plan["model"] or plan["reviewer"])
        self.assertEqual(self.shared_engine.get_attempt(attempt["attempt_id"])["status"], "RECONCILING")
        self.assertEqual(len(self.shared_engine.list_attempts(task_id=self.tid)), 1)
        self.assertFalse(self.agentapi.sent)

    def test_qa_transport_failure_is_not_a_negative_verdict(self):
        self._fixture_task()
        _, sha = self._candidate("offline-transport-dev", "green")
        self.agentapi.fail_send = True
        self._post("qa/dispatch", dict(task_id=self.tid, model="gemini-hydrogen", target_commit_sha=sha,
                                       conversation_id="conv-offline-qa"), 503, "offline-transport-qa")
        constraints = self._constraints()
        self.assertTrue(constraints["started"])
        self.assertFalse(constraints["passed"] or constraints["rejected"] or constraints["executor"])
        self._approval_denied("ATTEMPT_IN_FLIGHT")
        self.assertEqual(len(self.agentapi.sent), 1)

    def test_failed_bridge_dispatch_cleans_up_worktree_and_releases_slot(self) -> None:
        sess = self._login("s105-wire-otp-0002")
        # Explicit failure BEFORE private delivery: known not started.
        self.agentapi.get_conversation_metadata = lambda _: (_ for _ in ()).throw(
            EngineError(503, "UNAVAILABLE", "fixture: no session"))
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
