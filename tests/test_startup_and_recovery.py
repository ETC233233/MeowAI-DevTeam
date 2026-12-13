"""Unit tests for daily one-click startup, crash/restart lease recovery, and agentapi resolution."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam import open_console
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.neon_bridge import RealAgentApiClient


class OpenConsoleStartupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.neon_dir = self.root / "neon"
        self.log_dir = self.root / "logs"
        self.config_path = self.root / "config.plugin.json"
        self.config_path.write_text('{"mode":"bridge"}', encoding="utf-8")

    def test_ensure_bridge_running_spawns_with_log_and_waits_for_roles_file(self) -> None:
        spawned: list[dict] = []
        poll_calls = 0

        def fake_probe() -> bool:
            nonlocal poll_calls
            poll_calls += 1
            return (self.neon_dir / "roles.local.json").is_file() and poll_calls >= 3

        def fake_spawner(cmd, **kwargs):
            stdout_stream = kwargs.get("stdout")
            self.assertIsNotNone(stdout_stream)
            self.assertNotEqual(stdout_stream, subprocess.DEVNULL)
            self.assertEqual(kwargs.get("stderr"), subprocess.STDOUT)
            stdout_stream.write(b"bridge-booting\n")
            stdout_stream.flush()
            spawned.append({"cmd": list(cmd), "kwargs": kwargs})
            (self.neon_dir / "roles.local.json").write_text('{"leader":"' + "a" * 32 + '"}', encoding="utf-8")
            return object()

        ok = open_console.ensure_bridge_running(
            neon_dir=self.neon_dir,
            config_path=self.config_path,
            log_dir=self.log_dir,
            probe_fn=fake_probe,
            spawner=fake_spawner,
            sleep_fn=lambda _: None,
            timeout_seconds=1.0,
            poll_interval=0.25,
        )
        self.assertTrue(ok)
        self.assertEqual(len(spawned), 1)
        cmd = spawned[0]["cmd"]
        self.assertIn("meowteam", cmd)
        self.assertIn("--port", cmd)
        self.assertIn("8766", cmd)
        self.assertIn("--config", cmd)
        self.assertIn(str(self.config_path.resolve()), cmd)
        self.assertIn("--data-dir", cmd)
        self.assertIn(str(self.neon_dir.resolve()), cmd)

        bridge_log = self.log_dir / "bridge-8766.log"
        self.assertTrue(bridge_log.is_file())
        log_text = bridge_log.read_text(encoding="utf-8")
        self.assertIn("MeowAI launch", log_text)
        self.assertIn("bridge-booting", log_text)

    def test_ensure_hub_running_reuses_live_hub_without_spawning_duplicate(self) -> None:
        spawned: list[list[str]] = []

        ok = open_console.ensure_hub_running(
            neon_dir=self.neon_dir,
            log_dir=self.log_dir,
            probe_fn=lambda: True,
            spawner=lambda cmd, **kwargs: spawned.append(list(cmd)),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(ok)
        self.assertEqual(spawned, [])
        self.assertFalse((self.log_dir / "hub-8770.log").exists())

    def test_ensure_hub_running_writes_log_and_reports_log_path_on_timeout(self) -> None:
        spawned: list[dict] = []

        def fake_spawner(cmd, **kwargs):
            kwargs["stdout"].write(b"hub-crash-trace\n")
            kwargs["stdout"].flush()
            spawned.append({"cmd": list(cmd), "env": kwargs.get("env")})
            return object()

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            ok = open_console.ensure_hub_running(
                neon_dir=self.neon_dir,
                log_dir=self.log_dir,
                env={},
                probe_fn=lambda: False,
                spawner=fake_spawner,
                sleep_fn=lambda _: None,
                timeout_seconds=0.5,
                poll_interval=0.25,
            )
        self.assertFalse(ok)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0]["env"]["MEOW_HUB_NEON_DATA_DIR"], str(self.neon_dir.resolve()))
        hub_log = self.log_dir / "hub-8770.log"
        self.assertTrue(hub_log.is_file())
        self.assertIn("hub-crash-trace", hub_log.read_text(encoding="utf-8"))
        self.assertIn(
            os.path.normcase(os.path.normpath(str(hub_log))),
            os.path.normcase(err_buf.getvalue()),
        )

    def test_main_unified_starts_bridge_before_hub_and_skips_hub_if_bridge_fails(self) -> None:
        order: list[str] = []

        def fake_bridge(**_kwargs) -> bool:
            order.append("bridge")
            return False

        def fake_hub(**_kwargs) -> bool:
            order.append("hub")
            return True

        with (
            patch.object(open_console, "ensure_bridge_running", side_effect=fake_bridge),
            patch.object(open_console, "ensure_hub_running", side_effect=fake_hub),
            patch("sys.argv", ["open_console", "--team", "Unified", "--no-browser"]),
        ):
            rc = open_console.main()
        self.assertEqual(rc, 1)
        self.assertEqual(order, ["bridge"])

        order.clear()
        with (
            patch.object(open_console, "ensure_bridge_running", side_effect=lambda **_kw: order.append("bridge") or True),
            patch.object(open_console, "ensure_hub_running", side_effect=lambda **_kw: order.append("hub") or True),
            patch("sys.argv", ["open_console", "--team", "Unified", "--no-browser"]),
        ):
            rc = open_console.main()
        self.assertEqual(rc, 0)
        self.assertEqual(order, ["bridge", "hub"])


class HubStartupReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "hub"
        self.boot = self.root / "boot"
        self.v1_db = self.root / "meowai_v1.sqlite3"

    def test_build_hub_lifespan_reconciles_expired_leases_on_startup(self) -> None:
        # Simulate pre-crash state: task dispatched and RUNNING with an already-expired lease.
        now_box = [1_700_000_000.0]
        engine = V1ControlEngine(self.v1_db, clock=lambda: now_box[0])
        try:
            engine.set_pool_state(
                pool_id="gemini",
                availability="AVAILABLE",
                max_slots=1,
                ttl_seconds=600.0,
                source="test",
            )
            task = engine.create_task(actor="owner", objective="Crash recovery test")
            disp = engine.dispatch_attempt(
                actor="owner",
                task_id=task["task_id"],
                dispatch_id="disp-expired-01",
                model="gemini-neon",
                effort="high",
                lease_seconds=10.0,
            )
            attempt_id = disp["attempt"]["attempt_id"]
            with engine._tx() as conn:
                conn.execute(
                    "UPDATE attempts SET status='RUNNING', lease_expires_at=? WHERE attempt_id=?",
                    (1_600_000_000.0, attempt_id),
                )
        finally:
            engine.close()

        app = build_hub(
            MOUNTS[:1],
            port=8770,
            bridge_tokens={"neon": "t" * 36},
            state_dir=self.state,
            bootstrap_dir=self.boot,
            v1_db_path=self.v1_db,
            require_default_leader=False,
        )
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

        with TestClient(app, base_url="http://127.0.0.1:8770") as client:
            res = client.get("/api/hub/bridges")
            self.assertEqual(res.status_code, 200)
            att = app.state.v1_engine.get_attempt(attempt_id)
            self.assertEqual(att["status"], "RECONCILING")
            events = app.state.v1_engine.list_events(task_id=task["task_id"])
            self.assertTrue(
                any(
                    ev["event_type"] == "attempt.reconciling"
                    and ev["attempt_id"] == attempt_id
                    and (ev.get("payload_summary") or {}).get("reason") == "lease_timeout"
                    for ev in events
                )
            )

    def test_build_hub_lifespan_survives_non_fatal_reconcile_error(self) -> None:
        app = build_hub(
            MOUNTS[:1],
            port=8770,
            bridge_tokens={"neon": "t" * 36},
            state_dir=self.state,
            bootstrap_dir=self.boot,
            v1_db_path=self.v1_db,
            require_default_leader=False,
        )
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

        with (
            patch.object(app.state.v1_engine, "reconcile_timeouts", side_effect=RuntimeError("transient db error")),
            TestClient(app, base_url="http://127.0.0.1:8770") as client,
        ):
            res = client.get("/api/hub/bridges")
            self.assertEqual(res.status_code, 200)


class RealAgentApiResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.bin_dir = self.home / ".gemini" / "antigravity" / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)

    def test_falls_back_to_antigravity_bin_agentapi_bat_when_not_on_path(self) -> None:
        bat = self.bin_dir / "agentapi.bat"
        bat.write_text("@echo off\n", encoding="utf-8")
        client = RealAgentApiClient()
        with (
            patch("meowteam.v1.neon_bridge.shutil.which", return_value=None),
            patch("meowteam.v1.neon_bridge.Path.home", return_value=self.home),
        ):
            resolved = client._resolve_bin()
        self.assertEqual(resolved, str(bat))

    def test_falls_back_to_agentapi_cmd_and_raises_503_when_missing_everywhere(self) -> None:
        cmd_file = self.bin_dir / "agentapi.cmd"
        cmd_file.write_text("@echo off\n", encoding="utf-8")
        client = RealAgentApiClient()
        with (
            patch("meowteam.v1.neon_bridge.shutil.which", return_value=None),
            patch("meowteam.v1.neon_bridge.Path.home", return_value=self.home),
        ):
            self.assertEqual(client._resolve_bin(), str(cmd_file))

        cmd_file.unlink()
        with (
            patch("meowteam.v1.neon_bridge.shutil.which", return_value=None),
            patch("meowteam.v1.neon_bridge.Path.home", return_value=self.home),
        ):
            with self.assertRaises(EngineError) as ctx:
                client._resolve_bin()
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, "UNAVAILABLE")


@unittest.skipUnless(os.name == "nt", "Windows batch launcher test")
class StartMeowAiBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.launcher = self.root / "Start-MeowAI.cmd"
        src = Path(__file__).resolve().parents[1] / "Start-MeowAI.cmd"
        shutil.copyfile(src, self.launcher)
        (self.root / "Start-MeowAI.ps1").write_text(
            "param([switch]$NoBrowser)\r\n"
            "Write-Output \"PS1_INVOKED:NoBrowser=$NoBrowser\"\r\n"
            "$rc = if ($env:FAKE_LAUNCHER_RC) { [int]$env:FAKE_LAUNCHER_RC } else { 0 }\r\n"
            "exit $rc\r\n",
            encoding="utf-8",
        )

    def _run_launcher(self, *, launcher_rc: int) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["FAKE_LAUNCHER_RC"] = str(launcher_rc)
        return subprocess.run(
            ["cmd.exe", "/d", "/c", str(self.launcher), "-NoBrowser"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )

    def test_delegates_to_ps1_and_propagates_exit_code(self) -> None:
        ok_proc = self._run_launcher(launcher_rc=0)
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertIn("PS1_INVOKED:NoBrowser=True", ok_proc.stdout)

        fail_proc = self._run_launcher(launcher_rc=7)
        self.assertEqual(fail_proc.returncode, 7)
        self.assertIn("PS1_INVOKED:NoBrowser=True", fail_proc.stdout)


if __name__ == "__main__":
    unittest.main()
