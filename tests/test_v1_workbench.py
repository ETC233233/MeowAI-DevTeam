"""S1-04 acceptance tests: 8770 workbench V2, auth/CSRF, gate audit,
rejection of merge before verification, and approval invalidation after SHA/evidence change."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "s104-owner-secret-token-" + "a" * 24
BRIDGE_TOKEN = "s104-bridge-secret-token-" + "b" * 24


class V1WorkbenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {"MEOW_V1_REPO_MAP": ""}))
        self.repo = self.root / "fixture-repo"
        self.state = self.root / "hub"
        self.boot = self.root / "boot"
        self.neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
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

        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": self.neon.state.tokens["leader"]},
            state_dir=self.state,
            bootstrap_dir=self.boot,
            require_default_leader=False,
            owner_token=OWNER_TOKEN,
            repo_paths={"fixture": self.repo, "missing": self.root / "missing"},
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _login_session(self, code: str = "s104-otp-bootstrap-0001") -> dict[str, str]:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def _owner_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}

    def _bridge_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {BRIDGE_TOKEN}"}

    def test_four_views_and_local_assets(self) -> None:
        root = self.hub.get("/")
        self.assertEqual(root.status_code, 200)
        self.assertEqual(root.headers["cache-control"], "no-store")
        self.assertIn("default-src 'self'", root.headers["content-security-policy"])
        html = root.text
        self.assertEqual(re.findall(r'data-view="(\w+)"', html), ["board", "clients", "approval", "settings"])
        self.assertEqual(re.findall(r'<section id="(\w+)" class="view\b', html),
                         ["board", "clients", "approval", "settings"])
        self.assertIn('data-view="board" aria-current="page"', html)
        for label in ("任务看板", "客户端与模型", "审批与合并", "设置与审计"):
            self.assertIn(label, html)
        for element in ("composer", "drawer", "editor", "dispatch", "close-task", "reports",
                        "timeline", "client-cards", "override", "merge", "audit"):
            self.assertIn(f'id="{element}"', html)
        self.assertNotIn("<dialog", html)
        js = self.hub.get("/workbench.js").text
        for feature in ("final_message", "after_seq", "Idempotency-Key", "team/preview", "X-Task-Revision",
                        "/toggle", "/api/hub/quotas", "readings", "/api/hub/org", "Antigravity", "Codex / ChatGPT",
                        "DeepSeek Harness", "确认检查超时卡住任务"):
            self.assertIn(feature, js)
        css = self.hub.get("/workbench.css").text
        for theme in ("porcelain", "obsidian"):
            self.assertIn(f'html[data-theme="{theme}"]', css)

    def _git(self, *args: str) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
            env=env, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def _init_repo(self) -> str:
        self.repo.mkdir()
        self._git("init", "-b", "fixture-main")
        self._git("commit", "--allow-empty", "-m", "base")
        return self._git("rev-parse", "HEAD")

    def test_health_and_registered_repos_for_composer(self) -> None:
        self.assertEqual(self.hub.get("/health").json(), {"ok": True})
        base = self._init_repo()
        overview = self.hub.get("/api/v1/engine/overview", headers=self._owner_headers()).json()
        self.assertEqual(overview["registered_repos"], [
            {"repo_ref": "fixture", "head_sha": base}, {"repo_ref": "missing", "head_sha": ""},
        ])
        self.assertEqual(overview["verify_commands"],
                         list(self.hub_app.state.v1_orchestrator.verifier.allowed_commands))

    def test_owner_password_confirmation_requires_password_and_shares_login_rate_limit(self) -> None:
        leader = self._login_session()
        session = "/api/hub/session"
        password = " 本机密码 verified "
        body = {"password": password}
        legacy = self.hub.post(session + "/password-setup", headers=leader, json={"password": "leader-only-password"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        legacy_csrf = {"Origin": ORIGIN, "X-CSRF-Token": legacy.json()["csrf_token"]}
        engine = self.hub_app.state.v1_engine
        tid = engine.create_task(actor="leader", objective="password fixture")["task_id"]
        path = f"/api/v1/engine/tasks/{tid}/close"
        command = {"close_reason": "fixture"}
        self.assertEqual(self.hub.post(path, headers={**legacy_csrf, "X-Owner-Password": "leader-only-password"},
                                       json=command).status_code, 403)
        setup = self.hub.post(session + "/password-setup", headers=self._owner_headers(), json=body)
        self.assertEqual(setup.status_code, 200, setup.text)
        leader["X-CSRF-Token"] = setup.json()["csrf_token"]
        proof = {"X-Owner-Password": quote(password, safe=""), "X-Owner-Password-Encoding": "percent-utf8"}
        self.assertEqual(self.hub.post(path, headers=leader, json=command).status_code, 403)
        self.assertEqual(self.hub.post(path, headers={"Origin": ORIGIN, **proof}, json=command).status_code, 403)
        self.assertEqual(self.hub.post(path, headers={**leader, **proof, "Origin": "http://elsewhere.invalid"},
                                       json=command).status_code, 403)
        confirmed = self.hub.post(path, headers={**leader, **proof}, json=command)
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["status"], "CLOSED")
        for i in range(4):
            response = self.hub.post(path, headers={**leader, "X-Owner-Password": "incorrect"}, json=command)
            self.assertEqual(response.status_code, 403, i)
        locked = self.hub.post(session + "/password-login", headers={"Origin": ORIGIN},
                               json={"password": "incorrect"})
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(self.hub.post(path, headers={**leader, **proof}, json=command).status_code, 429)
        tid = engine.create_task(actor="leader", objective="bearer fixture")["task_id"]
        path = f"/api/v1/engine/tasks/{tid}/close"
        self.assertEqual(self.hub.post(path, headers=self._owner_headers(), json=command).status_code, 200)

    def test_owner_password_header_requires_authenticated_session_and_rejects_legacy_password_record(self) -> None:
        # B1: legacy password file without explicit owner_confirmation=True must NOT grant Owner confirmation
        # and MUST allow upgrading via Owner Bearer password-setup.
        pw_path = self.state / "workbench_password.local.json"
        salt = b"\x01" * 16
        legacy_pw = "legacy-pre-upgrade-pw"
        pw_path.parent.mkdir(parents=True, exist_ok=True)
        pw_path.write_text(json.dumps({
            "salt_hex": salt.hex(),
            "hash_hex": hashlib.scrypt(legacy_pw.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32).hex(),
            "created_at": 1700000000,
        }), encoding="utf-8")
        status_before = self.hub.get("/api/hub/session/password-status").json()
        self.assertTrue(status_before["configured"])
        self.assertFalse(status_before["owner_ready"])
        leader = self._login_session()
        engine = self.hub_app.state.v1_engine
        tid = engine.create_task(actor="leader", objective="legacy password upgrade")["task_id"]
        close_path = f"/api/v1/engine/tasks/{tid}/close"
        self.assertEqual(
            self.hub.post(close_path, headers={**leader, "X-Owner-Password": legacy_pw},
                          json={"close_reason": "legacy attempt"}).status_code,
            403,
        )
        password = "local-fixture-password"
        upgraded = self.hub.post("/api/hub/session/password-setup", headers=self._owner_headers(),
                                 json={"password": password})
        self.assertEqual(upgraded.status_code, 200, upgraded.text)
        self.assertTrue(self.hub.get("/api/hub/session/password-status").json()["owner_ready"])

        # B2: X-Owner-Password without an authenticated browser session cookie must be rejected (401).
        self.hub.cookies.clear()
        unauth = self.hub.post(close_path,
                               headers={"Origin": ORIGIN, "X-Owner-Password": password},
                               json={"close_reason": "fixture"})
        self.assertEqual(unauth.status_code, 401, unauth.text)
        # Standalone automation still works with Owner Bearer token.
        bearer_ok = self.hub.post(close_path, headers=self._owner_headers(), json={"close_reason": "fixture"})
        self.assertEqual(bearer_ok.status_code, 200, bearer_ok.text)

    def test_force_cancel_releases_each_supported_slot(self) -> None:
        leader = self._login_session()
        engine = self.hub_app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        for status in ("DISPATCHING", "RUNNING", "RECONCILING", "SUBMITTED"):
            with self.subTest(status=status):
                task = engine.create_task(actor="leader", objective=f"{status} fixture")
                tid = task["task_id"]
                dispatch_id = f"cancel-{status}"
                attempt = engine.dispatch_attempt(actor="leader", task_id=tid, dispatch_id=dispatch_id,
                                                  model="gemini-neon")["attempt"]
                aid = attempt["attempt_id"]
                if status == "RECONCILING":
                    engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id=dispatch_id, source="fixture")
                elif status != "DISPATCHING":
                    engine.receive_client_report(
                        task_id=tid, attempt_id=aid, dispatch_id=dispatch_id, report_id=f"report-{status}",
                        event_type="SUBMITTED" if status == "SUBMITTED" else "PROGRESS", commit_sha="a" * 40,
                    )
                overview = self.hub.get("/api/v1/engine/overview").json()
                self.assertEqual(overview["occupied_slots"], [
                    dict(attempt_id=aid, task_id=tid, dispatch_id=dispatch_id, pool_id="gemini",
                         status=status, objective=task["objective"]),
                ])
                path = f"/api/v1/engine/attempts/{aid}/cancel"
                body = dict(task_id=tid, dispatch_id=dispatch_id, reason="fixture", force_release=True)
                self.assertEqual(self.hub.post(path, headers=leader, json=body).status_code, 403)
                wrong = self.hub.post(path, headers=self._owner_headers(), json={**body, "task_id": "wrong"})
                self.assertEqual(wrong.status_code, 404)
                self.assertEqual(engine.get_pool_state("gemini")["in_use_slots"], 1)
                cancelled = self.hub.post(path, headers=self._owner_headers(), json=body)
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                self.assertEqual(cancelled.json()["attempt"]["status"], "CANCELLED")
                self.assertIsNone(engine.get_task(tid)["active_attempt_id"])
                self.assertEqual(engine.get_pool_state("gemini")["in_use_slots"], 0)
                owner_events = [e["event_type"] for e in engine.list_events(task_id=tid) if e["source"] == "owner"]
                expected = {
                    "DISPATCHING": ["attempt.cancel_requested", "attempt.dispatch_uncertain", "attempt.reconciled_cancelled"],
                    "RUNNING": ["attempt.cancel_requested", "attempt.dispatch_uncertain", "attempt.reconciled_cancelled"],
                    "RECONCILING": ["attempt.cancel_requested", "attempt.reconciled_cancelled"],
                    "SUBMITTED": ["attempt.cancel_requested", "attempt.cancelled"],
                }
                self.assertEqual(owner_events, expected[status])

    def test_reconciling_cancel_respects_force_release_flag_and_attempt_lock(self) -> None:
        engine = self.hub_app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        tid = engine.create_task(actor="leader", objective="reconciling cancel flag")["task_id"]
        att = engine.dispatch_attempt(actor="leader", task_id=tid, dispatch_id="rec-cancel-01",
                                      model="gemini-neon")["attempt"]
        aid = att["attempt_id"]
        engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id="rec-cancel-01", source="fixture")
        path = f"/api/v1/engine/attempts/{aid}/cancel"
        # B4: force_release=False marks cancel_requested without releasing the RECONCILING slot.
        soft = self.hub.post(path, headers=self._owner_headers(), json={
            "task_id": tid, "dispatch_id": "rec-cancel-01", "reason": "soft cancel", "force_release": False,
        })
        self.assertEqual(soft.status_code, 200, soft.text)
        self.assertEqual(soft.json()["outcome"], "CANCEL_REQUESTED")
        self.assertEqual(engine.get_attempt(aid)["status"], "RECONCILING")
        self.assertTrue(engine.get_attempt(aid)["cancel_requested"])
        self.assertEqual(engine.get_pool_state("gemini")["in_use_slots"], 1)
        # B4: force_release=True acquires _attempt_lock before releasing RECONCILING.
        lock_calls = []
        orig_lock = engine._attempt_lock
        def track_lock(attempt_id: str):
            lock_calls.append(attempt_id)
            return orig_lock(attempt_id)
        with patch.object(engine, "_attempt_lock", side_effect=track_lock):
            hard = self.hub.post(path, headers=self._owner_headers(), json={
                "task_id": tid, "dispatch_id": "rec-cancel-01", "reason": "hard release", "force_release": True,
            })
        self.assertEqual(hard.status_code, 200, hard.text)
        self.assertEqual(hard.json()["attempt"]["status"], "CANCELLED")
        self.assertEqual(engine.get_pool_state("gemini")["in_use_slots"], 0)
        self.assertGreaterEqual(lock_calls.count(aid), 2)

    def test_execute_git_merge_checks_review_binding_clean_tree_and_ancestry(self) -> None:
        base = self._init_repo()
        self._git("switch", "-c", "candidate")
        (self.repo / "candidate.txt").write_text("candidate", encoding="utf-8")
        self._git("add", "candidate.txt")
        self._git("commit", "-m", "candidate")
        sha = self._git("rev-parse", "HEAD")
        self._git("switch", "fixture-main")
        engine = self.hub_app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        tid = engine.create_task(actor="leader", objective="merge fixture", repo_ref="fixture",
                                 base_sha=base, verify_cmd_id="fixture")["task_id"]
        attempt = engine.dispatch_attempt(actor="leader", task_id=tid, dispatch_id="merge-fixture",
                                          model="gemini-neon")["attempt"]
        aid = attempt["attempt_id"]
        evidence = "fixture/evidence.json"
        engine.receive_client_report(task_id=tid, attempt_id=aid, dispatch_id="merge-fixture", report_id="merge-submit",
                                     event_type="SUBMITTED", commit_sha=sha)
        path = f"/api/v1/engine/tasks/{tid}/approve-merge"
        body = dict(attempt_id=aid, commit_sha=sha, evidence_ref=evidence, execute_git_merge=True)

        def post(**changes):
            return self.hub.post(path, headers=self._owner_headers(), json={**body, **changes})

        self.assertEqual(post().json()["code"], "TASK_NOT_VERIFIED")
        engine.record_verification(actor="verifier", task_id=tid, attempt_id=aid, commit_sha=sha,
                                   verify_cmd_id="fixture", exit_code=0, evidence_ref=evidence, log_summary="passed")
        self.assertEqual(post().json()["code"], "QA_REQUIRED")
        self.assertEqual(self._git("rev-parse", "HEAD"), base)
        # The E2E suite exercises the trusted QA pipeline. Seed its positive decision here.
        with patch.object(engine, "review_constraints", return_value={"passed": True, "rejected": False}):
            self.assertEqual(post(evidence_ref="stale").json()["code"], "STALE_APPROVAL")
            dirty = self.repo / "dirty.txt"
            dirty.write_text("leave intact", encoding="utf-8")
            blocked = post()
            self.assertEqual((blocked.status_code, blocked.json()["code"]), (409, "DIRTY_WORKTREE"))
            self.assertEqual(self._git("rev-parse", "HEAD"), base)
            self.assertEqual(dirty.read_text(encoding="utf-8"), "leave intact")
            self._git("switch", "-c", "diverged")
            self._git("add", "dirty.txt")
            self._git("commit", "-m", "diverged")
            previous = self._git("rev-parse", "HEAD")
            blocked = post()
            self.assertEqual((blocked.status_code, blocked.json()["code"]), (409, "NOT_FAST_FORWARD"))
            self.assertEqual(self._git("rev-parse", "HEAD"), previous)
            self.assertFalse(engine.list_approvals(task_id=tid))
            self._git("switch", "fixture-main")
            # B3: reason > 500 chars must fail 422 before moving Git HEAD.
            too_long = post(reason="r" * 501)
            self.assertEqual(too_long.status_code, 422)
            self.assertEqual(self._git("rev-parse", "HEAD"), base)
            # B3: if DB approve_merge fails unexpectedly after ff-only, Git HEAD rolls back cleanly when unmodified.
            with patch.object(engine, "approve_merge", side_effect=RuntimeError("db write failed")):
                with self.assertRaises(RuntimeError):
                    post()
            self.assertEqual(self._git("rev-parse", "HEAD"), base)
            self.assertEqual(engine.get_task(tid)["status"], "VERIFIED")
            # B3: if concurrent worktree edit happens before rollback, never wipe it; report MERGE_ROLLBACK_REQUIRED.
            concurrent_file = self.repo / "concurrent.txt"
            def fail_with_concurrent_edit(*_args, **_kwargs):
                concurrent_file.write_text("keep user edit", encoding="utf-8")
                raise RuntimeError("db write failed")
            with patch.object(engine, "approve_merge", side_effect=fail_with_concurrent_edit):
                conflict = post()
            self.assertEqual((conflict.status_code, conflict.json()["code"]), (409, "MERGE_ROLLBACK_REQUIRED"))
            self.assertEqual(self._git("rev-parse", "HEAD"), sha)
            self.assertEqual(concurrent_file.read_text(encoding="utf-8"), "keep user edit")
            concurrent_file.unlink()
            self._git("reset", "--hard", "--quiet", base)
            # B3: if git reset itself fails during rollback, report MERGE_ROLLBACK_REQUIRED instead of hiding split state.
            orig_run_git = self.hub_app.state.v1_orchestrator.worktree_manager._run_git
            def fail_reset(directory, *args, **kwargs):
                if "reset" in args:
                    raise OSError("reset failed")
                return orig_run_git(directory, *args, **kwargs)
            with (
                patch.object(engine, "approve_merge", side_effect=RuntimeError("db write failed")),
                patch.object(self.hub_app.state.v1_orchestrator.worktree_manager, "_run_git", side_effect=fail_reset),
            ):
                failed_rb = post()
            self.assertEqual((failed_rb.status_code, failed_rb.json()["code"]), (409, "MERGE_ROLLBACK_REQUIRED"))
            self.assertEqual(self._git("rev-parse", "HEAD"), sha)
            self._git("reset", "--hard", "--quiet", base)
            merged = post()
        self.assertEqual(merged.status_code, 200, merged.text)
        self.assertEqual(self._git("rev-parse", "HEAD"), sha)
        self.assertEqual(merged.json()["status"], "MERGED")
        self.assertEqual(merged.json()["merged_sha"], sha)
        self.assertEqual(engine.list_approvals(task_id=tid)[0]["merged_sha"], sha)

    def test_workbench_ux_controls(self) -> None:
        html = self.hub.get("/").text
        js = self.hub.get("/workbench.js").text
        for label in ("停止并释放槽位", "只读调查", "改代码（自动隔离工作树）", "自动测试", "独立复核", "待合并",
                      "查看底层审计事件", "同时在本地仓库执行 fast-forward 合并", "改用 Owner 令牌"):
            self.assertIn(label, html)
        self.assertIn('<details id="task-audit">', html)
        self.assertIn('<details id="options">', html)
        self.assertIn('list="registered-repos"', html)
        self.assertIn('name="owner_password"', html)
        for feature in ("X-Owner-Password", "showModal", "occupied_slots", "force_release:true",
                        "registered_repos", "verify_commands", "verified_commit_sha", "execute_git_merge"):
            self.assertIn(feature, js)

    def test_patch_validates_and_preserves_immutable_history(self) -> None:
        headers = self._login_session()
        created = self.hub.post("/api/v1/engine/tasks", headers=headers, json={
            "objective": "原目标", "base_sha": "a123", "verify_cmd_id": "tests",
        }).json()
        tid = created["task_id"]
        path = f"/api/v1/engine/tasks/{tid}"
        self.assertEqual(self.hub.patch("/api/v1/engine/tasks/missing", headers=headers,
                                       json={"objective": "new"}).status_code, 404)
        for invalid in ({}, {"objective": "  "}, {"objective": None}, {"context": None},
                        {"acceptance_criteria": []}, {"acceptance_criteria": ["bad"] * 13},
                        {"acceptance_criteria": [" "]}, {"repo_ref": "x" * 501}, {"context": "x" * 12001},
                        {"status": "MERGED"}, {"base_sha": "b"}, {"verify_cmd_id": "other"},
                        {"active_attempt_id": "abc"}, {"dispatch_frozen": False}):
            with self.subTest(keys=list(invalid)):
                self.assertEqual(self.hub.patch(path, headers=headers, json=invalid).status_code, 422)
        self.assertEqual(self.hub.get(path).json()["task"], created)
        patch = {"objective": "新目标", "context": "内部上下文", "repo_ref": "sample",
                 "acceptance_criteria": ["测试", "复核"]}
        first = self.hub.patch(path, headers=headers, json=patch)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertGreater(first.json()["updated_at"], created["updated_at"])
        stale = self.hub.patch(path, headers={**headers, "X-Task-Revision": created["updated_at"]},
                               json={"objective": "旧版"})
        self.assertEqual(stale.status_code, 409)
        second = self.hub.patch(path, headers=self._owner_headers(), json={"context": ""})
        self.assertEqual(second.status_code, 200)
        expected = {**created, **patch, "context": "", "updated_at": second.json()["updated_at"]}
        data = self.hub.get(path).json()
        self.assertEqual(data["task"], expected)
        self.assertEqual([e["event_type"] for e in data["events"]], ["task.created", "task.updated", "task.updated"])
        _, first_event, second_event = data["events"]
        self.assertEqual(first_event["source"], "leader")
        self.assertEqual(second_event["source"], "owner")
        self.assertEqual(first_event["payload_summary"]["changed_fields"], sorted(patch))
        self.assertNotIn(patch["context"], str(first_event))
        engine = self.hub_app.state.v1_engine
        with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"), engine._tx() as conn:
            conn.execute("UPDATE events SET source='changed' WHERE seq=?", (first_event["seq"],))
        self.assertEqual(self.hub.post(path + "/close", headers=headers, json={"close_reason":"done"}).status_code, 403)
        self.assertEqual(self.hub.post(path + "/close", headers=self._owner_headers(),
                                       json={"close_reason":"done"}).status_code, 200)
        self.assertEqual(self.hub.patch(path, json=patch, headers=headers).status_code, 409)

    def test_latest_attempt_and_long_task_report_do_not_mix_tasks(self) -> None:
        headers = self._login_session()
        engine = self.hub_app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        tid = engine.create_task(actor="leader", objective="执行")["task_id"]
        other = engine.create_task(actor="leader", objective="另一项")["task_id"]
        path = f"/api/v1/engine/tasks/{tid}"
        att = engine.dispatch_attempt(actor="leader", task_id=tid, dispatch_id="board-report-01",
                                      model="gemini-neon")["attempt"]
        self.assertEqual(self.hub.patch(path, json={"repo_ref": "changed"}, headers=headers).status_code, 409)
        reply = "<b>纯文本</b>\n" + "完整回复" * 1000
        for i in range(101):
            engine.receive_client_report(task_id=tid, attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"],
                                         report_id=f"report-{i}", event_type="PROGRESS",
                                         payload={"final_message": reply} if i == 100 else {"step": i})
        overview = self.hub.get("/api/v1/engine/overview").json()
        tasks = {t["task_id"]: t for t in overview["tasks"]}
        self.assertEqual(tasks[tid]["last_model_id"], "gemini-neon")
        self.assertEqual(tasks[tid]["last_attempt_status"], "RUNNING")
        self.assertIsNone(tasks[other]["last_model_id"])
        self.assertEqual(overview["events"][-1]["report_id"], "report-100")
        initial = self.hub.get(path).json()["events"]
        page = self.hub.get("/api/v1/engine/events", params={"task_id": tid, "after_seq": initial[-1]["seq"]})
        tail = page.json()["events"]
        self.assertTrue(all(e["task_id"] == tid for e in initial + tail))
        self.assertEqual(tail[-1]["payload_summary"]["final_message"], reply)

    def test_toggle_updates_live_routes_persistence_and_audit(self) -> None:
        headers = self._login_session()
        path = "/api/v1/engine/profiles/gemini-neon/toggle"
        for enabled in (False, True):
            response = self.hub.post(path, json={"enabled": enabled}, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            data = self.hub.get("/api/v1/engine/overview").json()
            self.assertEqual("gemini-neon" in data["profiles"]["active_route_models"], enabled)
            self.assertEqual(data["events"][-1]["event_type"], "model.toggled")
            self.assertEqual(data["events"][-1]["source"], "leader")
            persisted = json.loads((self.state / "model_toggles.json").read_text(encoding="utf-8"))
            self.assertIs(persisted["gemini-neon"], enabled)

    def test_auth_csrf_and_gate_override_audit_flow(self) -> None:
        # Unauthenticated overview / events rejected
        self.assertEqual(self.hub.get("/api/v1/engine/overview").status_code, 401)
        self.assertEqual(self.hub.get("/api/v1/engine/events").status_code, 401)

        sess = self._login_session("s104-otp-bootstrap-0002")

        # Cross-origin & missing CSRF rejected with 403
        self.assertEqual(
            self.hub.post("/api/v1/engine/tasks", json={"objective": "bad origin"}, headers={"Origin": "http://evil.local", "X-CSRF-Token": sess["X-CSRF-Token"]}).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post("/api/v1/engine/tasks", json={"objective": "no csrf"}, headers={"Origin": ORIGIN}).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post("/api/v1/engine/reconcile-timeouts", json={}, headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong"}).status_code,
            403,
        )

        # Create V1 task with valid session + CSRF
        t_res = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "S1-04 gate audit test", "repo_ref": "meowlauncher", "base_sha": "f67848a", "verify_cmd_id": "test_resource_filters"},
            headers=sess,
        )
        self.assertEqual(t_res.status_code, 201, t_res.text)
        tid = t_res.json()["task_id"]

        # Pool is UNKNOWN -> auto-dispatch blocked and audited
        blocked = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess, "Idempotency-Key": "s104-disp-unk-01"},
        )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["code"], "QUOTA_UNKNOWN")

        # Non-Owner session cannot grant override; Owner token grants audited one-time override
        ov_payload = {"task_id": tid, "pool_id": "gemini", "account_ref": "google-ai-pro", "reason": "Owner verified manual start"}
        self.assertEqual(self.hub.post("/api/v1/engine/overrides", json=ov_payload, headers=sess).status_code, 403)
        ov_ok = self.hub.post("/api/v1/engine/overrides", json=ov_payload, headers=self._owner_headers())
        self.assertEqual(ov_ok.status_code, 201, ov_ok.text)
        ov_id = ov_ok.json()["override_id"]

        # Overview reflects real server-computed pools, overrides, and audit events
        ov_view = self.hub.get("/api/v1/engine/overview", headers=sess)
        self.assertEqual(ov_view.status_code, 200)
        data = ov_view.json()
        gemini_pool = next(p for p in data["pools"] if p["pool_id"] == "gemini")
        self.assertEqual(gemini_pool["effective_availability"], "UNKNOWN")
        self.assertTrue(any(o["override_id"] == ov_id for o in data["overrides"]))
        self.assertTrue(any(e["event_type"] == "gate.override_granted" for e in data["events"]))
        self.assertTrue(any(e["event_type"] == "audit.rejected" for e in data["events"]))

    def test_rejects_merge_before_verification_and_invalidates_stale_sha_or_evidence_approval(self) -> None:
        engine = self.hub_app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        sess = self._login_session("s104-otp-bootstrap-0003")

        # 1. Create & dispatch task
        tid = self.hub.post(
            "/api/v1/engine/tasks",
            json={"objective": "Approval binding check", "repo_ref": "meowlauncher", "base_sha": "f67848a", "verify_cmd_id": "test_resource_filters"},
            headers=sess,
        ).json()["task_id"]
        att1 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess, "Idempotency-Key": "s104-disp-appr-01"},
        ).json()["attempt"]
        sha1 = "1111111111111111111111111111111111111111"

        # 2. Client submits candidate SHA (SUBMITTED, NOT yet VERIFIED)
        rep = self.hub.post(
            "/api/v1/engine/reports",
            json={
                "task_id": tid,
                "attempt_id": att1["attempt_id"],
                "dispatch_id": att1["dispatch_id"],
                "report_id": "s104-rep-01",
                "event_type": "SUBMITTED",
                "commit_sha": sha1,
            },
            headers=self._bridge_headers(),
        )
        self.assertEqual(rep.status_code, 403)
        # Engine-level seed for the stale-approval test; HTTP writer success is
        # exercised with a bound synthetic host in test_v1_e2e_wiring.
        engine.receive_client_report(task_id=tid, attempt_id=att1["attempt_id"], dispatch_id=att1["dispatch_id"],
                                     report_id="s104-rep-01", event_type="SUBMITTED", commit_sha=sha1)

        # 3. Owner merge approval BEFORE Verifier passes MUST be rejected (409 TASK_NOT_VERIFIED)
        pre_merge = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/approve-merge",
            json={
                "attempt_id": att1["attempt_id"],
                "commit_sha": sha1,
                "evidence_ref": "evidence/ev1.json",
                "merged_sha": "9999999999999999999999999999999999999999",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(pre_merge.status_code, 409)
        self.assertEqual(pre_merge.json()["code"], "TASK_NOT_VERIFIED")

        # 4. Verifier passes attempt 1 at (sha1, evidence/ev1.json)
        engine.record_verification(
            actor="verifier",
            task_id=tid,
            attempt_id=att1["attempt_id"],
            commit_sha=sha1,
            verify_cmd_id="test_resource_filters",
            exit_code=0,
            evidence_ref="evidence/ev1.json",
            log_summary="10 tests OK",
        )

        # 5. Owner reopens task -> a newer attempt 2 is verified at (sha2, evidence/ev2.json)
        reopen = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/reopen",
            json={"reason": "need extra edge case before merge"},
            headers=self._owner_headers(),
        )
        self.assertEqual(reopen.status_code, 200)
        self.assertEqual(reopen.json()["status"], "OPEN")

        att2 = self.hub.post(
            "/api/v1/engine/dispatch",
            json={"task_id": tid, "model": "gemini-neon"},
            headers={**sess, "Idempotency-Key": "s104-disp-appr-02"},
        ).json()["attempt"]
        sha2 = "2222222222222222222222222222222222222222"
        engine.receive_client_report(task_id=tid, attempt_id=att2["attempt_id"], dispatch_id=att2["dispatch_id"],
                                     report_id="s104-rep-02", event_type="SUBMITTED", commit_sha=sha2)
        engine.record_verification(
            actor="verifier",
            task_id=tid,
            attempt_id=att2["attempt_id"],
            commit_sha=sha2,
            verify_cmd_id="test_resource_filters",
            exit_code=0,
            evidence_ref="evidence/ev2.json",
            log_summary="11 tests OK",
        )

        # 6. Old approval referencing att1/sha1/ev1 OR mismatched evidence/SHA MUST be rejected (409 STALE_APPROVAL)
        for bad_binding in (
            {"attempt_id": att1["attempt_id"], "commit_sha": sha1, "evidence_ref": "evidence/ev1.json"},
            {"attempt_id": att2["attempt_id"], "commit_sha": sha1, "evidence_ref": "evidence/ev2.json"},
            {"attempt_id": att2["attempt_id"], "commit_sha": sha2, "evidence_ref": "evidence/ev1.json"},
        ):
            stale = self.hub.post(
                f"/api/v1/engine/tasks/{tid}/approve-merge",
                json={**bad_binding, "merged_sha": "8888888888888888888888888888888888888888"},
                headers=self._owner_headers(),
            )
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()["code"], "STALE_APPROVAL")

        # 7. Non-Owner session cannot approve merge even with exact binding
        non_owner = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/approve-merge",
            json={
                "attempt_id": att2["attempt_id"],
                "commit_sha": sha2,
                "evidence_ref": "evidence/ev2.json",
                "merged_sha": "8888888888888888888888888888888888888888",
            },
            headers=sess,
        )
        self.assertEqual(non_owner.status_code, 403)

        # 8. Even an exact Owner binding requires an independent review
        ok_merge = self.hub.post(
            f"/api/v1/engine/tasks/{tid}/approve-merge",
            json={
                "attempt_id": att2["attempt_id"],
                "commit_sha": sha2,
                "evidence_ref": "evidence/ev2.json",
                "merged_sha": "8888888888888888888888888888888888888888",
                "reason": "Owner verified final SHA",
            },
            headers=self._owner_headers(),
        )
        self.assertEqual(ok_merge.status_code, 409, ok_merge.text)
        self.assertEqual(ok_merge.json()["code"], "QA_REQUIRED")
        detail = self.hub.get(f"/api/v1/engine/tasks/{tid}", headers=sess).json()
        self.assertFalse(detail["approvals"])


if __name__ == "__main__":
    unittest.main()
