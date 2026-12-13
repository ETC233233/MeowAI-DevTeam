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

from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.neon_bridge import RealAgentApiClient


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
