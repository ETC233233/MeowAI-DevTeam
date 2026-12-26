"""Tests for minimal V1 8770 MCP coordination, exclusive session report binding, and read-auth hardening."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.mcp_v1 import CockpitHubClient, build_v1_mcp
from scripts import setup_mcp_bindings
from scripts.setup_mcp_bindings import _build_codex_toml, _build_deepseek_yaml, _write_atomic

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = secrets.token_urlsafe(36)


class V1McpCoordinationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        self.neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
        cm = TestClient(self.neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.ASGITransport(app=self.neon),
            bridge_tokens={"neon": self.neon.state.tokens["leader"]},
            state_dir=self.root / "hub",
            bootstrap_dir=self.root / "boot",
            require_default_leader=False,
            v1_db_path=self.root / "v1.sqlite3",
            owner_token=OWNER_TOKEN,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _owner_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {OWNER_TOKEN}", "Origin": ORIGIN}

    def _issue_and_register(
        self,
        *,
        member_id: str,
        name: str,
        provider: str,
        client_app: str,
        model_id: str,
        role: str,
        session_id: str,
    ) -> tuple[str, str]:
        res = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            headers=self._owner_headers(),
            json={
                "client_app": client_app,
                "model_id": model_id,
                "session_id": session_id,
                "ttl_seconds": 3600,
            },
        )
        self.assertEqual(res.status_code, 201, res.text)
        data = res.json()
        binding_id = data["binding_id"]
        token = data["mcp_token"]

        reg = self.hub.post(
            "/api/hub/org/members",
            headers=self._owner_headers(),
            json={
                "member_id": member_id,
                "name": name,
                "provider": provider,
                "role": role,
                "group_id": "meowai",
                "mcp_binding_id": binding_id,
                "client_kind": client_app,
                "model": model_id,
                "session_id": session_id,
            },
        )
        self.assertIn(reg.status_code, (200, 201), reg.text)
        return binding_id, token

    def test_forged_bearer_rejected_on_all_v1_read_endpoints(self) -> None:
        bad_headers = {"Authorization": "Bearer totally-forged-token-12345", "Origin": ORIGIN}
        for path in (
            "/api/v1/engine/tasks",
            "/api/v1/engine/overview",
            "/api/v1/engine/events",
            "/api/v1/engine/pools/gemini",
            "/api/v1/engine/overrides",
            "/api/v1/engine/profiles",
            "/api/v1/engine/client-capabilities",
            "/api/v1/engine/tasks/nonexistent/handoffs",
        ):
            r = self.hub.get(path, headers=bad_headers)
            self.assertEqual(r.status_code, 403, f"{path} should reject forged bearer, got {r.status_code}")

    def test_leader_mcp_coordination_and_exclusive_session_report_binding(self) -> None:
        _, leader_tok = self._issue_and_register(
            member_id="gemini-leader",
            name="Gemini Leader",
            provider="antigravity",
            client_app="antigravity",
            model_id="gemini-neon",
            role="leader",
            session_id="sess-leader-01",
        )
        _, peer_same_model_tok = self._issue_and_register(
            member_id="gemini-peer",
            name="Gemini Peer Same Model",
            provider="antigravity",
            client_app="antigravity",
            model_id="gemini-neon",
            role="implementer",
            session_id="sess-leader-02",
        )
        _, dev_tok = self._issue_and_register(
            member_id="codex-dev",
            name="Codex Dev",
            provider="openai",
            client_app="chatgpt",
            model_id="gpt-6.2-sol",
            role="implementer",
            session_id="sess-dev-01",
        )
        leader_h = {"Authorization": f"Bearer {leader_tok}", "Origin": ORIGIN}
        peer_h = {"Authorization": f"Bearer {peer_same_model_tok}", "Origin": ORIGIN}
        dev_h = {"Authorization": f"Bearer {dev_tok}", "Origin": ORIGIN}

        # Non-leader MCP cannot create task
        self.assertEqual(
            self.hub.post("/api/v1/engine/tasks", headers=dev_h, json={"objective": "Unauthorized"}).status_code,
            403,
        )

        # Leader MCP CAN create task
        url = "/api/v1/engine/subscriptions"
        for headers in (dev_h, peer_h):
            self.assertEqual(self.hub.get(url, headers=headers).status_code, 403)
        response = self.hub.get(url, headers=leader_h)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["advice"]["advisory_only"])
        self.assertEqual(response.headers["cache-control"], "no-store")

        r_create = self.hub.post(
            "/api/v1/engine/tasks",
            headers=leader_h,
            json={"objective": "Read-only audit via Leader MCP", "acceptance_criteria": ["Check routes"]},
        )
        self.assertEqual(r_create.status_code, 201, r_create.text)
        task_id = r_create.json()["task_id"]

        # Leader MCP CANNOT call Owner-only close
        self.assertEqual(
            self.hub.post(
                f"/api/v1/engine/tasks/{task_id}/close",
                headers=leader_h,
                json={"close_reason": "Leader trying to close"},
            ).status_code,
            403,
        )

        eng = self.hub_app.state.v1_engine
        eng.set_pool_state(pool_id="gemini", availability="AVAILABLE")

        # 1) Dispatch WITHOUT a bound session -> MCP report MUST fail closed with 403
        r_unbound = self.hub.post(
            "/api/v1/engine/dispatch",
            headers={**leader_h, "Idempotency-Key": "idem-unbound-0001"},
            json={"task_id": task_id, "model": "gemini-neon"},
        )
        self.assertEqual(r_unbound.status_code, 201, r_unbound.text)
        u_att = r_unbound.json()["attempt"]
        r_rep_unbound = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=leader_h,
            json={
                "task_id": task_id,
                "attempt_id": u_att["attempt_id"],
                "dispatch_id": u_att["dispatch_id"],
                "report_id": "rep-unbound-1",
                "event_type": "PROGRESS",
                "payload": {"note": "must be rejected"},
            },
        )
        self.assertEqual(r_rep_unbound.status_code, 403)
        eng.fail_attempt(attempt_id=u_att["attempt_id"], dispatch_id=u_att["dispatch_id"], reason="cleanup", source="test")

        # 2) Dispatch WITH an exclusive bound session matching sess-leader-01
        bound_sess = eng.bind_session(
            adapter_id="antigravity-mcp",
            provider_account_ref="google-ai-pro",
            external_session_ref="sess-leader-01",
            trust_level="L2",
            requested_model="gemini-neon",
            requested_effort="high",
            verification_basis="test:mcp-binding",
        )
        r_disp = self.hub.post(
            "/api/v1/engine/dispatch",
            headers={**leader_h, "Idempotency-Key": "idem-bound-0001"},
            json={"task_id": task_id, "model": "gemini-neon", "session_id": bound_sess["session_id"]},
        )
        self.assertEqual(r_disp.status_code, 201, r_disp.text)
        attempt_id = r_disp.json()["attempt"]["attempt_id"]
        dispatch_id = r_disp.json()["attempt"]["dispatch_id"]

        # Same model, DIFFERENT MCP session -> MUST be rejected with 403
        r_wrong_sess = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=peer_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-peer-1",
                "event_type": "PROGRESS",
                "payload": {"note": "wrong session same model"},
            },
        )
        self.assertEqual(r_wrong_sess.status_code, 403)

        # Matching session trying to spoof reserved audit keys -> MUST be rejected with 422
        r_spoof = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=leader_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-spoof-1",
                "event_type": "PROGRESS",
                "payload": {"mcp_binding_id": "spoofed-id"},
            },
        )
        self.assertEqual(r_spoof.status_code, 422)

        # Matching exclusive session with clean payload -> 200 RECORDED
        r_ok = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=leader_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-ok-1",
                "event_type": "PROGRESS",
                "payload": {"note": "exclusive session verified"},
            },
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["outcome"], "RECORDED")

        # Forbidden status VERIFIED -> 403
        r_forge_ver = self.hub.post(
            "/api/v1/engine/mcp/reports",
            headers=leader_h,
            json={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": "rep-forge-ver",
                "event_type": "VERIFIED",
                "payload": {},
            },
        )
        self.assertEqual(r_forge_ver.status_code, 403)

    def _scoped_attempt(self):
        binding_id, token = self._issue_and_register(
            member_id="engineer", name="Engineer", provider="antigravity", client_app="antigravity",
            model_id="gemini-neon", role="implementer", session_id="worker",
        )
        eng = self.hub_app.state.v1_engine
        eng.set_pool_state(pool_id="gemini", availability="AVAILABLE")
        session = eng.bind_session(
            adapter_id="antigravity-mcp", provider_account_ref="test", external_session_ref="worker",
            trust_level="L2", requested_model="gemini-neon", requested_effort="high",
            session_token="short-lived", token_ttl_seconds=300,
        )
        task = eng.create_task(actor="owner", objective="Audit the task board")
        attempt = eng.dispatch_attempt(
            actor="owner", task_id=task["task_id"], model="gemini-neon",
            dispatch_id="pinned-dispatch", session_id=session["session_id"],
        )["attempt"]
        body = {key: attempt[key] for key in ("task_id", "dispatch_id", "attempt_id")}
        body.update(event_type="PROGRESS", report_id="progress-one")
        return eng, session["session_id"], binding_id, token, body

    def _post_scoped(self, token, body):
        return self.hub.post(
            "/api/v1/engine/mcp/reports", headers={"Authorization": f"Bearer {token}", "Origin": ORIGIN},
            json=body,
        )

    def test_report_pins_original_mcp_credential_even_if_same_external_session_is_reissued(self):
        eng, sid, binding_id, token, body = self._scoped_attempt()
        replacement = self.hub_app.state.cockpit.issue_mcp_binding(
            client_app="antigravity", model_id="gemini-neon", session_id="worker"
        )
        self.assertEqual(self._post_scoped(replacement["mcp_token"], body).status_code, 403)
        self.assertEqual(self._post_scoped(token, {**body, "session_id": "another"}).status_code, 403)
        self.assertEqual(self._post_scoped(token, {**body, "payload": {"model_verification": {}}}).status_code, 422)
        self.assertEqual(self._post_scoped(token, body).status_code, 200)
        self.assertEqual(eng.get_session(sid)["mcp_binding_id"], binding_id)
        self.hub_app.state.cockpit.revoke_mcp_binding(binding_id)
        self.assertEqual(self._post_scoped(replacement["mcp_token"], {**body, "report_id": "new"}).status_code, 403)
        self.assertEqual(self._post_scoped(token, body).status_code, 403)

    def test_report_rechecks_lost_and_expired_platform_sessions_in_transaction(self):
        eng, sid, _, token, body = self._scoped_attempt()
        with eng._tx() as conn:
            conn.execute("UPDATE sessions SET token_expires_at=? WHERE session_id=?", (eng._now() - 2, sid))
        self.assertEqual(self._post_scoped(token, body).status_code, 403)
        with eng._tx() as conn:
            conn.execute("UPDATE sessions SET token_expires_at=? WHERE session_id=?", (eng._now() + 300, sid))
        eng.mark_session_lost(session_id=sid, reason="disconnect")
        self.assertEqual(self._post_scoped(token, body).status_code, 403)
        self.assertEqual(eng.get_attempt(body["attempt_id"])["status"], "DISPATCHING")

    def test_report_rechecks_mcp_revocation_after_http_authentication(self):
        eng, _, binding_id, token, body = self._scoped_attempt()
        receive = eng.receive_client_report

        def revoke_then_report(**kwargs):
            self.hub_app.state.cockpit.revoke_mcp_binding(binding_id)
            return receive(**kwargs)

        with patch.object(eng, "receive_client_report", side_effect=revoke_then_report):
            self.assertEqual(self._post_scoped(token, body).status_code, 403)
        self.assertEqual(eng.get_attempt(body["attempt_id"])["status"], "DISPATCHING")

    def test_empty_token_file_fails_closed_without_env_fallback(self) -> None:
        empty_tok = self.root / "empty.token"
        empty_tok.write_text("   \n", encoding="utf-8")
        script = Path(__file__).resolve().parents[1] / "meowteam" / "v1" / "mcp_v1.py"
        env = {**os.environ, "MEOW_COCKPIT_TOKEN": "should-never-be-used"}
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(script),
                "--client",
                "antigravity",
                "--model",
                "gemini-neon",
                "--session-id",
                "sess-empty-test",
                "--token-file",
                str(empty_tok),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Token file is empty", proc.stderr)

    def test_explicit_empty_or_whitespace_token_file_arg_fails_closed(self) -> None:
        script = Path(__file__).resolve().parents[1] / "meowteam" / "v1" / "mcp_v1.py"
        env = {**os.environ, "MEOW_COCKPIT_TOKEN": "should-never-be-used"}
        for bad_arg in ("", "   "):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(script),
                    "--client",
                    "antigravity",
                    "--model",
                    "gemini-neon",
                    "--session-id",
                    "sess-empty-arg",
                    "--token-file",
                    bad_arg,
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--token-file must be a non-empty file path", proc.stderr)

    def test_secret_write_fails_closed_before_replace_when_windows_acl_fails(self) -> None:
        secret_dir = self.root / "acl-fail"
        secret_dir.mkdir()
        dest = secret_dir / "member.token"
        with patch.object(setup_mcp_bindings, "os", wraps=setup_mcp_bindings.os) as platform_os, patch.object(
            setup_mcp_bindings, "_protect_windows_acl", side_effect=PermissionError("acl failed")
        ):
            platform_os.name = "nt"
            with self.assertRaises(PermissionError):
                _write_atomic(dest, "secret-token-value\n", secret=True)
        self.assertFalse(dest.exists())
        self.assertEqual(list(secret_dir.iterdir()), [])

    def test_setup_mcp_bindings_sanitizes_stderr_on_errors_and_uncaught_exceptions(self) -> None:
        import io
        from contextlib import redirect_stderr

        # 1) _toml_literal never echoes raw input value in ValueError
        secret_path = r"C:\secret'token-xyz\path"
        with self.assertRaises(ValueError) as ctx:
            setup_mcp_bindings._toml_literal(secret_path)
        self.assertNotIn("token-xyz", str(ctx.exception))
        self.assertNotIn(secret_path, str(ctx.exception))

        # 2) Top-level _run_cli catches unexpected exceptions without printing traceback or secret details
        buf = io.StringIO()
        with patch.object(
            setup_mcp_bindings,
            "main",
            side_effect=RuntimeError("Bearer super-secret-owner-token http://127.0.0.1:8770/secret"),
        ), redirect_stderr(buf):
            rc = setup_mcp_bindings._run_cli([])
        self.assertEqual(rc, 1)
        err = buf.getvalue()
        self.assertIn("setup_mcp_bindings failed (RuntimeError)", err)
        self.assertNotIn("super-secret-owner-token", err)
        self.assertNotIn("http://127.0.0.1:8770", err)
        self.assertNotIn("Traceback", err)

        # 3) Missing or unreadable owner token file never leaks file path in stderr
        buf2 = io.StringIO()
        missing = self.root / "private-owner-dir" / "owner_token.local.txt"
        with redirect_stderr(buf2):
            rc2 = setup_mcp_bindings._run_cli(["--owner-token-file", str(missing)])
        self.assertEqual(rc2, 2)
        self.assertNotIn("private-owner-dir", buf2.getvalue())

    def test_workbench_password_setup_login_and_rate_limit(self) -> None:
        h = {"Origin": ORIGIN}
        st0 = self.hub.get("/api/hub/session/password-status", headers=h)
        self.assertEqual(st0.status_code, 200)
        self.assertFalse(st0.json()["configured"])

        # First-time setup sets salted scrypt hash and issues session cookie
        r_set = self.hub.post("/api/hub/session/password-setup", headers=h, json={"password": "meow-local-pass-123"})
        self.assertEqual(r_set.status_code, 200, r_set.text)
        self.assertTrue(r_set.json()["authenticated"])
        pw_file = self.root / "hub" / "workbench_password.local.json"
        self.assertTrue(pw_file.is_file())
        self.assertNotIn("meow-local-pass-123", pw_file.read_text(encoding="utf-8"))

        # Second setup is rejected with 409
        self.assertEqual(
            self.hub.post("/api/hub/session/password-setup", headers=h, json={"password": "another-pass-456"}).status_code,
            409,
        )

        # Wrong password -> 401 x4 then 5th triggers 429 rate limit
        for _ in range(4):
            self.assertEqual(
                self.hub.post("/api/hub/session/password-login", headers=h, json={"password": "wrong-password"}).status_code,
                401,
            )
        self.assertEqual(
            self.hub.post("/api/hub/session/password-login", headers=h, json={"password": "wrong-password"}).status_code,
            429,
        )

    def test_setup_mcp_bindings_generators_produce_valid_toml_and_absolute_paths(self) -> None:
        member = {
            "member_id": "codex-dev",
            "client_app": "chatgpt",
            "model_id": "gpt-6.2-sol",
            "session_id": "sess-codex-dev-01",
        }
        toml_text = _build_codex_toml(
            r"C:\Python315\python.exe",
            Path("."),
            member,
            Path("relative.token"),
            8770,
        )
        parsed = tomllib.loads(toml_text)
        args = parsed["mcp_servers"]["meowai_codex_dev"]["args"]
        self.assertTrue(Path(args[1]).is_absolute())
        self.assertTrue(Path(args[-1]).is_absolute())

        yaml_text = _build_deepseek_yaml(
            r"C:\Python315\python.exe",
            Path("."),
            {**member, "member_id": "deepseek-dev", "client_app": "deepseek_harness"},
            Path("relative.token"),
            8770,
        )
        self.assertIn('command: "C:\\\\Python315\\\\python.exe"', yaml_text)

    def test_build_v1_mcp_registers_coordination_tools(self) -> None:
        hub = CockpitHubClient(
            client_app="antigravity",
            default_model="gemini-neon",
            session_id="sess-test-01",
            token="tok-ascii-12345",
        )
        mcp = build_v1_mcp(hub)
        names = set(mcp._tool_manager._tools.keys())
        for expected in (
            "cockpit_heartbeat",
            "cockpit_poll_inbox",
            "cockpit_ack_message",
            "cockpit_push_message",
            "cockpit_reply_to_source",
            "v1_list_tasks",
            "v1_get_subscriptions",
            "v1_get_task",
            "v1_propose_team",
            "v1_create_task",
            "v1_dispatch_task",
            "v1_qa_dispatch",
            "v1_submit_report",
        ):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
