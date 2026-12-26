"""First-run, reuse and restart behavior, using only disposable local state."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from starlette.testclient import TestClient

from meowteam import launcher
from meowteam.unified import build_hub


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8770"


class LocalRegistrationTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.state = Path(td.name) / "state"
        self.env = patch.dict(os.environ, {k:v for k, v in os.environ.items() if not k.startswith("MEOW")}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_local_registration_disables_side_effects_even_with_runner_flags(self):
        os.environ.update(MEOW_V1_ENABLE_DEEPSEEK_DISPATCH="1", MEOW_V1_ENABLE_CODEX_DISPATCH="1")
        app = build_hub(state_dir=self.state, local_only=True, owner_token="x"*36)
        headers = {"Authorization": "Bearer " + "x"*36, "Origin": ORIGIN}
        with (
            patch.object(app.state.v1_engine, "reconcile_timeouts") as reconcile,
            TestClient(app, base_url=ORIGIN) as client,
        ):
            self.assertFalse(app.state.v1_scheduler.is_running)
            self.assertIsNone(app.state.deepseek_adapter)
            self.assertIsNone(app.state.codex_adapter)
            self.assertIsNone(app.state.cockpit)
            self.assertIsNone(app.state.v1_engine.direct_reader)
            reconcile.assert_not_called()
            self.assertEqual(client.get("/api/v1/engine/overview").status_code, 401)
            data = client.get("/api/v1/engine/overview", headers=headers).json()
            self.assertTrue(data["local_only"])
            self.assertEqual(data["schema_version"], app.state.v1_engine.schema_version)
            create = client.post("/api/v1/engine/tasks", headers=headers, json={"objective": "register"})
            self.assertEqual(create.status_code, 201)
            task = create.json()
            path = "/api/v1/engine/tasks/" + task["task_id"]
            edit = client.patch(path, headers={**headers, "X-Task-Revision": task["updated_at"]},
                                json={"objective": "edited"})
            self.assertEqual(edit.status_code, 200)
            self.assertEqual(client.get(path, headers=headers).json()["task"]["objective"], "edited")
            for blocked in [
                "/api/v1/engine/dispatch", "/api/v1/engine/qa/dispatch", "/api/v1/engine/reports",
                "/api/v1/engine/desktop/queue", "/api/v1/engine/desktop/complete",
                "/api/v1/engine/reconcile-timeouts", "/api/v1/engine/settings/deepseek-quota/refresh",
                "/api/v1/engine/overrides", "/api/v1/cockpit/mcp/bindings", "/api/hub/dispatch",
                "/api/hub/neon/tasks", path + "/approve-merge",
            ]:
                with self.subTest(endpoint=blocked):
                    result = client.post(blocked, json={}, headers=headers)
                    self.assertEqual(result.status_code, 409)
                    self.assertEqual(result.json()["code"], "LOCAL_ONLY")
            self.assertEqual(client.get(path, headers=headers).json()["attempts"], [])
            self.assertEqual(client.post(path + "/close", json={"close_reason": "finished"},
                                         headers=headers).status_code, 200)

    def test_auto_mode_is_sticky_and_connected_mode_requires_real_provisioning(self):
        launcher._configure(self.state)
        self.assertEqual(launcher._mode("auto", {}), "local")
        self.assertEqual(launcher._mode("auto", {"mode": "connected"}), "connected")
        with self.assertRaisesRegex(RuntimeError, "leader"):
            build_hub(state_dir=self.state)
        roles = self.state / "bridge-neon" / "roles.local.json"
        roles.parent.mkdir(parents=True)
        roles.write_text("{}")
        self.assertEqual(launcher._mode("auto", {}), "connected")
        self.assertEqual(launcher._mode("auto", {"mode": "local"}), "local")

    def test_login_link_is_one_use_and_only_the_digest_is_persisted(self):
        app = build_hub(state_dir=self.state, local_only=True)
        with (
            TestClient(app, base_url=ORIGIN) as client,
            patch.object(launcher.os, "startfile", create=True) as start,
            patch.object(launcher.webbrowser, "open") as browser,
        ):
            launcher._open_browser(self.state, 8770)
            link = (start if os.name == "nt" else browser).call_args.args[0]
            code = urlsplit(link).fragment.split("=", 1)[1]
            record = self.state / "bootstrap" / (hashlib.sha256(code.encode()).hexdigest() + ".json")
            self.assertNotIn(code, record.read_text())
            for status in (200, 401):
                response = client.post("/api/hub/session/exchange", headers={"Origin": ORIGIN}, json={"code": code})
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertEqual(response.json()["role"], "leader")
            self.assertFalse(record.exists())

    def test_port_conflict_does_not_write_credentials_or_bootstrap(self):
        with socket.socket() as taken, patch.object(launcher, "_open_browser") as browser:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            with self.assertRaises(launcher.LaunchError):
                launcher.launch(self.state, taken.getsockname()[1], "auto", True)
            browser.assert_not_called()
        self.assertFalse((self.state / "owner_token.local.txt").exists())
        self.assertFalse((self.state / "bootstrap").exists())

    def test_does_not_reuse_an_unrelated_healthy_server_or_switch_modes(self):
        previous = {"instance":"test-launcher", "port":8770, "mode":"local"}
        with patch.object(launcher.httpx, "get", return_value=httpx.Response(200, json={"ok":True})):
            self.assertFalse(launcher._reuse(8770, previous, "local"))
        with patch.object(launcher.httpx, "get",
                          return_value=httpx.Response(200, headers={"X-MeowAI-Instance":"test-launcher"})):
            with self.assertRaises(launcher.LaunchError):
                launcher._reuse(8770, previous, "connected")


@contextlib.contextmanager
def running_launcher(state: Path, port: int):
    """Launch the actual CLI, with no inherited client configuration."""
    url = f"http://127.0.0.1:{port}"
    command = [sys.executable, "-m", "meowteam.launcher", "--no-browser", "--port", str(port),
               "--state-dir", str(state)]
    env = {k:v for k,v in os.environ.items() if not k.startswith("MEOW")}
    with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
        try:
            with httpx.Client(base_url=url, headers={"Origin":url}, trust_env=False, timeout=2) as client:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise AssertionError(proc.stdout.read())
                    try:
                        health = client.get("/health")
                        if health.status_code == 200 and health.headers.get("X-MeowAI-Instance"):
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    raise AssertionError("No launcher health response")
                yield client, command, env
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


class LauncherProcessTests(unittest.TestCase):
    def test_first_run_reuse_restart_without_opening_a_browser(self):
        with socket.socket() as temp:
            temp.bind(("127.0.0.1", 0))
            port = temp.getsockname()[1]
        # The explicit Owner file requires non-world-writable ancestors, including on CI.
        with tempfile.TemporaryDirectory(dir=Path.home()) as td:
            state = Path(td) / "fresh"
            with running_launcher(state, port) as (client, command, env):
                owner = (state / "owner_token.local.txt").read_text().strip()
                auth = {"Authorization": f"Bearer {owner}"}
                response = client.post("/api/v1/engine/tasks", headers=auth, json={"objective": "first boot"})
                self.assertEqual(response.status_code, 201)
                task_id = response.json()["task_id"]
                marker = launcher._last_instance(state)
                self.assertEqual(marker["mode"], "local")
                second = subprocess.run(command, env=env, cwd=ROOT, capture_output=True, timeout=20)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertNotIn(owner.encode(), second.stdout + second.stderr)
                self.assertEqual(launcher._last_instance(state), marker)
                self.assertEqual(list((state / "bootstrap").iterdir()), [])
            with running_launcher(state, port) as (client, _, _):
                overview = client.get("/api/v1/engine/overview", headers=auth).json()
                self.assertTrue(overview["local_only"])
                self.assertEqual([t["task_id"] for t in overview["tasks"]], [task_id])
                self.assertNotEqual(launcher._last_instance(state)["instance"], marker["instance"])
