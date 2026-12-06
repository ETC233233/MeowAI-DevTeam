import sqlite3
from contextlib import closing
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx

from meowteam import codex_wake as wake


TASK = "a" * 32
OTHER = "b" * 32
TOKEN = "t" * 32
EXE = Path(r"C:\Bundled\codex.exe")


class PreflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = {"role": "codex", "mode": "bridge"}
        self.task = {
            "task_id": TASK, "assignee": "codex", "status": "queued",
            "operation": "analysis", "risk": "low",
            "context": "PRIVATE TEST CONTEXT", "objective": "PRIVATE TEST OBJECTIVE",
        }
        self.event = {"task_id": TASK, "type": "task.assigned", "recipient": "codex"}
        self.paths = []
        self.task_path = f"/api/v1/tasks/{TASK}"
        self.events_path = f"{self.task_path}/events"

    def handle(self, request):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.host, "127.0.0.1")
        self.assertEqual(request.url.port, 18774)
        self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
        self.paths.append(request.url.path)
        if request.url.path == "/api/v1/me":
            return httpx.Response(200, json=self.identity)
        if request.url.path == self.task_path:
            return httpx.Response(200, json=self.task)
        self.assertEqual(request.url.path, self.events_path)
        self.assertEqual(dict(request.url.params), {"after": "0", "limit": "1"})
        return httpx.Response(200, json={"events": [self.event]})

    async def check(self):
        await wake.check_target(TASK, TOKEN, transport=httpx.MockTransport(self.handle))

    async def test_reads_only_identity_and_exact_task_routes(self):
        await self.check()
        self.assertEqual(self.paths, ["/api/v1/me", self.task_path, self.events_path])
        command = wake.child_command(EXE, TASK)
        self.assertNotIn(self.task["context"], "\n".join(command))
        self.assertNotIn(self.task["objective"], "\n".join(command))

    async def test_rejects_wrong_role_and_mode_before_task_read(self):
        for identity in ({"role": "owner", "mode": "bridge"},
                         {"role": "codex", "mode": "mock"}):
            with self.subTest(identity=identity):
                self.paths.clear()
                self.identity = identity
                with self.assertRaises(wake.PreflightError):
                    await self.check()
                self.assertEqual(self.paths, ["/api/v1/me"])

    async def test_rejects_ineligible_task_before_events(self):
        for key, value in (
            ("assignee", "claude"), ("status", "running"), ("operation", "demo_worktree"),
            ("risk", "medium"), ("task_id", OTHER),
        ):
            with self.subTest(key=key):
                original = self.task[key]
                self.task[key] = value
                self.paths.clear()
                with self.assertRaises(wake.PreflightError):
                    await self.check()
                self.assertEqual(self.paths, ["/api/v1/me", self.task_path])
                self.task[key] = original

    async def test_rejects_event_for_different_task_or_type(self):
        for task_id, kind in ((OTHER, "task.assigned"), (TASK, "run.claimed")):
            with self.subTest(task_id=task_id, kind=kind):
                self.event.update(task_id=task_id, type=kind)
                with self.assertRaisesRegex(wake.PreflightError, "event did not match"):
                    await self.check()

    async def test_redirect_is_rejected_without_following(self):
        def redirect(request):
            self.assertEqual(request.url.path, "/api/v1/me")
            return httpx.Response(307, headers={"Location": "http://example.invalid/"})

        with self.assertRaisesRegex(wake.PreflightError, "307"):
            await wake.check_target(TASK, TOKEN, transport=httpx.MockTransport(redirect))


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / "canary.db"

    def read_state(self):
        with closing(sqlite3.connect(self.state)) as db:
            return db.execute(
                "SELECT state FROM launches WHERE task_id=?", (TASK,),
            ).fetchone()[0]

    def test_default_does_not_check_platform_or_launch(self):
        with patch.object(wake, "check_target") as check, patch.object(wake, "launch") as launch:
            self.assertEqual(wake.main([]), 0)
        check.assert_not_called()
        launch.assert_not_called()

    def test_commits_before_spawn_and_passes_token_only_in_environment(self):
        def child(argv, **options):
            self.assertEqual(self.read_state(), "launching")
            self.assertEqual(argv[0], str(EXE))
            self.assertNotIn(TOKEN, "\n".join(argv))
            self.assertIn(f'"task_id":"{TASK}"', argv[-1])
            self.assertIn("read-only", argv)
            self.assertIn("never", argv)
            self.assertIn('mcp_servers.meowai_codex.enabled_tools=["claim_task","submit_report"]', argv)
            self.assertEqual(options["env"][wake.TOKEN_NAME], TOKEN)
            self.assertEqual(options["cwd"], wake.PROJECT)
            self.assertFalse(options["shell"])
            self.assertEqual(options["timeout"], wake.CHILD_SECONDS)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(wake.subprocess, "run", side_effect=child) as run:
            self.assertEqual(wake.launch(EXE, TASK, TOKEN, self.state), "child_exited")
            self.assertEqual(wake.launch(EXE, TASK, TOKEN, self.state), "suppressed")
        run.assert_called_once()
        self.assertEqual(self.read_state(), "child_exited")

    def test_ambiguous_interruption_and_restart(self):
        with patch.object(wake.subprocess, "run", side_effect=KeyboardInterrupt) as run:
            with self.assertRaises(KeyboardInterrupt):
                wake.launch(EXE, TASK, TOKEN, self.state)
            self.assertEqual(self.read_state(), "launching")
            self.assertEqual(wake.launch(EXE, TASK, TOKEN, self.state), "suppressed")
        run.assert_called_once()

    def test_timeout_is_uncertain_and_suppresses_retry(self):
        error = subprocess.TimeoutExpired(str(EXE), wake.CHILD_SECONDS)
        with patch.object(wake.subprocess, "run", side_effect=error) as run:
            self.assertEqual(wake.launch(EXE, TASK, TOKEN, self.state), "uncertain")
            self.assertEqual(wake.launch(EXE, TASK, TOKEN, self.state), "suppressed")
        run.assert_called_once()
        self.assertEqual(self.read_state(), "uncertain")

    def test_concurrent_process_reservations_share_one_winner(self):
        barrier = threading.Barrier(2, timeout=5)

        def reserve():
            barrier.wait()
            return wake.reserve_launch(self.state, TASK)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.read_state(), "launching")