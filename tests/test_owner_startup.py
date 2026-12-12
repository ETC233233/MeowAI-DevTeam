"""Permissions through the production module entry point with disposable credentials."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from meowteam.private_directory import protect_directory, verify_role_file

MEMBERS = "/api/hub/org/members"
BINDINGS = "/api/v1/cockpit/mcp/bindings"
HEARTBEAT = "/api/v1/cockpit/mcp/heartbeat"
TASKS = "/api/v1/engine/tasks"
MODEL = "gpt-6.2-sol"
SESSION = "r1-startup-test-session"
REPO = Path(__file__).resolve().parents[1]


def write_private(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)


class OwnerStartupTests(unittest.TestCase):
    def test_rejects_multiple_links_before_opening_credential(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test-role"
            write_private(path, "fixture")
            real_lstat = Path.lstat

            def two_links(item):
                info = real_lstat(item)
                if item != path:
                    return info
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=2,
                                       st_file_attributes=getattr(info, "st_file_attributes", 0))

            with patch.object(Path, "lstat", two_links):
                with self.assertRaisesRegex(PermissionError, "regular bridge role file"):
                    verify_role_file(path)

    @contextmanager
    def start(self, mode):
        # Windows can grant sandbox users Modify rights on the default Temp directory.
        parent = Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" else None
        if os.name != "nt" and mode in {"explicit", "unsafe-explicit-parent"}:
            parent = Path.home().resolve()
        with tempfile.TemporaryDirectory(prefix="r1-owner-", dir=parent, ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            state = root / "MeowAI" / "hub"
            bridge = root / "neon"
            protect_directory(state)
            protect_directory(bridge)
            owner = secrets.token_urlsafe(36)
            leader = secrets.token_urlsafe(36)
            bridge_member = secrets.token_urlsafe(36)
            write_private(bridge / "roles.local.json", json.dumps({"leader": leader, "gemini-neon": bridge_member}))

            env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("MEOW_", "MEOWTEAM_"))}
            env.update(LOCALAPPDATA=str(root), MEOW_HUB_NEON_DATA_DIR=str(bridge))
            default_file = state / "owner_token.local.txt"
            if mode == "default":
                write_private(default_file, owner)
            elif mode in {"explicit", "missing-explicit", "unsafe-explicit-parent"}:
                explicit_parent = state
                if mode == "unsafe-explicit-parent":
                    shared = root / "shared"
                    shared.mkdir()
                    shared.chmod(0o777)
                    explicit_parent = shared / "private"
                    protect_directory(explicit_parent)
                explicit = explicit_parent / "separate-owner.txt"
                default_owner = owner if mode == "missing-explicit" else secrets.token_urlsafe(36)
                write_private(default_file, default_owner)
                env["MEOW_HUB_OWNER_TOKEN_FILE"] = str(explicit)
                if mode != "missing-explicit":
                    write_private(explicit, owner)
            elif mode == "malformed":
                owner = "too-short"
                write_private(default_file, owner)
            elif mode == "mcp-token":
                owner = "mcp-chatgp-" + owner
                write_private(default_file, owner)
            elif mode == "legacy-token":
                owner = bridge_member
                write_private(default_file, bridge_member)
            elif mode == "linked":
                linked = state / "credential-with-another-link.txt"
                write_private(linked, owner)
                try:
                    os.link(linked, default_file)
                except PermissionError as exc:
                    if os.name != "nt" or getattr(exc, "winerror", None) != 5:
                        raise
                    self.skipTest("Windows sandbox denied creation of the hard-link fixture")

            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            origin = f"http://127.0.0.1:{port}"
            output = root / "server.log"
            with output.open("wb") as log:
                process = subprocess.Popen(
                    [sys.executable, "-B", "-m", "meowteam.unified", "--port", str(port)],
                    cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                )
                try:
                    with httpx.Client(base_url=origin, trust_env=False, timeout=2) as client:
                        until = time.monotonic() + 15
                        while True:
                            if process.poll() is not None or time.monotonic() >= until:
                                details = output.read_text(encoding="utf-8", errors="replace")
                                for credential in (owner, leader):
                                    details = details.replace(credential, "[redacted]")
                                self.fail(f"isolated formal process failed to start ({mode}): {details[-2500:]}")
                            try:
                                if client.get("/api/hub/bridges").status_code == 200:
                                    break
                            except httpx.HTTPError:
                                pass
                            time.sleep(0.05)
                        otp = secrets.token_urlsafe(20)
                        otp_path = state / "bootstrap" / (hashlib.sha256(otp.encode()).hexdigest() + ".json")
                        write_private(otp_path, json.dumps({"role": "leader", "expires_at": time.time() + 120}))
                        response = client.post("/api/hub/session/exchange", json={"code": otp},
                                               headers={"Origin": origin})
                        self.assertEqual(response.status_code, 200)
                        browser = {"Origin": origin, "X-CSRF-Token": response.json()["csrf_token"]}
                        yield client, origin, owner, browser, state
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=6)
            self.assertFalse(owner.encode() in output.read_bytes(), "Owner credential leaked into logs")

    @staticmethod
    def bearer(origin, token):
        return {"Origin": origin, "Authorization": f"Bearer {token}"}

    @staticmethod
    def member(binding_id=None, role="member"):
        return {"member_id": "formal-member", "name": "Formal test member", "provider": "test",
                "role": role, "client_kind": "chatgpt", "model": MODEL, "session_id": SESSION,
                "mcp_binding_id": binding_id}

    @staticmethod
    def issue():
        return {"client_app": "chatgpt", "model_id": MODEL, "session_id": SESSION}

    def assert_writes_denied(self, client, headers, binding_id):
        self.assertEqual(client.post(MEMBERS, headers=headers, json=self.member(binding_id, "leader")).status_code, 403)
        self.assertEqual(client.post(BINDINGS, headers=headers, json=self.issue()).status_code, 403)
        self.assertEqual(client.delete(f"{BINDINGS}/{binding_id}", headers=headers).status_code, 403)
        self.assertEqual(client.post("/api/hub/approvals", headers=headers, json={"assignee": "claude"}).status_code, 403)
        self.assertEqual(client.post("/api/v1/engine/overrides", headers=headers, json={}).status_code, 403)

    def test_formal_default_file_owner_operations_and_revocation(self):
        with self.start("default") as (client, origin, owner, browser, state):
            owner_auth = self.bearer(origin, owner)
            result = client.post(BINDINGS, headers=owner_auth, json=self.issue())
            self.assertEqual(result.status_code, 201)
            binding = result.json()
            mcp_auth = self.bearer(origin, binding["mcp_token"])
            bid = binding["binding_id"]
            for headers in (browser, self.bearer(origin, secrets.token_urlsafe(36)), mcp_auth):
                self.assert_writes_denied(client, headers, bid)
            self.assertEqual(client.get("/api/hub/org").json(), {"groups": []})
            self.assertEqual(client.post(MEMBERS, headers=owner_auth, json=self.member(bid)).status_code, 201)
            self.assertEqual(client.post(MEMBERS, headers=owner_auth, json=self.member(bid, "leader")).status_code, 201)
            self.assertEqual(client.post(HEARTBEAT, headers=mcp_auth, json={"live_status": "IDLE"}).status_code, 200)
            member = client.get("/api/hub/org").json()["groups"][0]["members"][0]
            self.assertEqual((member["role"], member["status"]), ("leader", "IDLE"))
            self.assertEqual(client.post(MEMBERS, headers=owner_auth, json=self.member(None, "leader")).status_code, 201)
            self.assertIsNone(client.get("/api/hub/org").json()["groups"][0]["members"][0]["mcp_binding_id"])
            self.assertEqual(client.post(MEMBERS, headers=owner_auth, json=self.member(bid, "leader")).status_code, 201)
            self.assertEqual(client.post(HEARTBEAT, headers=mcp_auth, json={"live_status": "IDLE"}).status_code, 200)
            for _ in range(2):
                revoked = client.delete(f"{BINDINGS}/{bid}", headers=owner_auth)
                self.assertEqual(revoked.json(), {"binding_id": bid, "status": "REVOKED"})
            self.assertEqual(client.post(HEARTBEAT, headers=mcp_auth, json={}).status_code, 403)
            self.assertEqual(client.get(BINDINGS).json()["bindings"][0]["status"], "REVOKED")
            member = client.get("/api/hub/org").json()["groups"][0]["members"][0]
            self.assertEqual((member["role"], member["status"], member["mcp_binding_id"]), ("leader", "OFFLINE", bid))
            self.assertFalse(owner in client.get("/api/v1/cockpit/mcp-config").text)
            self.assertFalse(owner.encode() in (state / "org.sqlite3").read_bytes())

    def test_formal_task_create_and_control_auth(self):
        with self.start("default") as (client, origin, owner, browser, _):
            owner_auth = self.bearer(origin, owner)
            issued = client.post(BINDINGS, headers=owner_auth, json=self.issue())
            self.assertEqual(issued.status_code, 201)
            mcp_auth = self.bearer(origin, issued.json()["mcp_token"])
            body = {"objective": "Exercise formal task authorization"}
            no_cookie = httpx.Client(base_url=origin, trust_env=False, timeout=2)
            with no_cookie:
                self.assertEqual(no_cookie.post(TASKS, headers={"Origin": origin}, json=body).status_code, 401)
                malformed = {"Origin": origin, "Authorization": "Basic ignored"}
                self.assertEqual(no_cookie.post(TASKS, headers=malformed, json=body).status_code, 401)
            for rejected in (self.bearer(origin, secrets.token_urlsafe(36)), mcp_auth):
                self.assertEqual(client.post(TASKS, headers=rejected, json=body).status_code, 403)
                # Authorization precedes payload parsing or state changes on control routes.
                for path in ("qa/dispatch", "tasks/t/handoffs", "handoffs/h/reconcile",
                             "handoffs/h/resume", "handoffs/h/cancel", "reconcile-timeouts", "pools/p/sync"):
                    with self.subTest(path=path):
                        denied = client.post(f"/api/v1/engine/{path}", headers=rejected, json={})
                        self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(client.post(TASKS, headers={"Origin": origin}, json=body).status_code, 403)
            self.assertEqual(client.get(TASKS).json()["tasks"], [])
            created = {}
            for role, headers in (("owner", owner_auth), ("leader", browser)):
                response = client.post(TASKS, headers=headers, json=body)
                self.assertEqual(response.status_code, 201, response.text)
                created[response.json()["task_id"]] = role
            events = client.get("/api/v1/engine/events").json()["events"]
            sources = {e["task_id"]: e["source"] for e in events if e["event_type"] == "task.created"}
            self.assertEqual(sources, created)

    @unittest.skipUnless(os.name != "nt", "Unix directory modes")
    def test_formal_unsafe_explicit_unix_ancestor_fails_closed(self):
        with self.start("unsafe-explicit-parent") as (client, origin, owner, browser, _):
            supplied = self.bearer(origin, owner)
            self.assertEqual(client.post(TASKS, headers=supplied, json={"objective": "Rejected"}).status_code, 403)
            self.assertEqual(client.get(TASKS, headers=browser).json()["tasks"], [])

    def test_formal_explicit_private_path(self):
        with self.start("explicit") as (client, origin, owner, _, _):
            self.assertEqual(client.post(BINDINGS, headers=self.bearer(origin, owner),
                                         json=self.issue()).status_code, 201)

    def test_formal_missing_invalid_unsafe_or_reused_credentials_fail_closed(self):
        cases = ("missing", "missing-explicit", "malformed", "mcp-token", "legacy-token", "linked")
        for mode in cases:
            with self.subTest(mode=mode), self.start(mode) as (client, origin, owner, browser, _):
                self.assert_writes_denied(client, self.bearer(origin, owner), "absent-binding")
                self.assert_writes_denied(client, browser, "absent-binding")
                self.assertEqual(client.get("/api/hub/org").json(), {"groups": []})
                self.assertEqual(client.get(BINDINGS).json(), {"bindings": []})


if __name__ == "__main__":
    unittest.main()
