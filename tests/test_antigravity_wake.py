import subprocess
import tempfile
import unittest
from pathlib import Path

from meowteam.antigravity_wake import NeonWakeWatcher
from meowteam.protocol import TaskInput
from meowteam.store import Store


class FakeSender:
    def __init__(self, *, fail_once: bool = False):
        self.calls: list[dict] = []
        self.fail_once = fail_once

    def __call__(self, *, conversation_id, task_id, role, agentapi_bin=None, title="", as_user=False):
        self.calls.append(
            {
                "conversation_id": conversation_id,
                "task_id": task_id,
                "role": role,
                "title": title,
                "as_user": as_user,
            }
        )
        if self.fail_once:
            self.fail_once = False
            return subprocess.CompletedProcess(args=["agentapi"], returncode=1, stdout="", stderr="transient error")
        return subprocess.CompletedProcess(args=["agentapi"], returncode=0, stdout="ok", stderr="")


def make_task(assignee: str = "gemini-neon", objective: str = "Synthetic wake test") -> TaskInput:
    return TaskInput(
        objective=objective,
        context="Synthetic marker: TEST-1234",
        acceptance_criteria=["Report marker."],
        assignee=assignee,
        risk="low",
        operation="analysis",
    )


class AntigravityWakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "meowteam.sqlite3"
        self.state_path = self.root / "state.json"
        self.store = Store(self.db_path)
        self.addCleanup(self.store.close)

    def test_ignores_historical_tasks_and_wakes_only_new_target_role_once(self) -> None:
        # Historical queued task before watcher starts must NOT be replayed.
        self.store.create("leader", make_task(assignee="gemini-neon", objective="Historical task"))

        sender = FakeSender()
        watcher = NeonWakeWatcher(
            db_path=self.db_path,
            role="gemini-neon",
            conversation_id="conv-123",
            state_path=self.state_path,
            sender=sender,
        )
        watcher.initialize()
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(sender.calls, [])

        # Task for another role must be ignored.
        self.store.create("leader", make_task(assignee="codex", objective="Other role task"))
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(sender.calls, [])

        # New task for gemini-neon must wake once.
        created = self.store.create("leader", make_task(assignee="gemini-neon", objective="New neon task"))
        task_id = created["task_id"]
        self.assertEqual(watcher.poll_once(), [task_id])
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(sender.calls[0]["conversation_id"], "conv-123")
        self.assertEqual(sender.calls[0]["task_id"], task_id)

        # Repeated polling and watcher restart must NOT duplicate wake for the same task_id.
        self.assertEqual(watcher.poll_once(), [])
        restarted = NeonWakeWatcher(
            db_path=self.db_path,
            role="gemini-neon",
            conversation_id="conv-123",
            state_path=self.state_path,
            sender=sender,
        )
        restarted.initialize()
        self.assertEqual(restarted.poll_once(), [])
        self.assertEqual(len(sender.calls), 1)

    def test_retries_after_transient_send_failure(self) -> None:
        sender = FakeSender(fail_once=True)
        watcher = NeonWakeWatcher(
            db_path=self.db_path,
            role="gemini-neon",
            conversation_id="conv-123",
            state_path=self.state_path,
            sender=sender,
        )
        watcher.initialize()

        created = self.store.create("leader", make_task(assignee="gemini-neon", objective="Retry task"))
        task_id = created["task_id"]

        # First poll fails transiently; cursor should not skip the task.
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(len(sender.calls), 1)

        # Second poll succeeds and records task_id.
        self.assertEqual(watcher.poll_once(), [task_id])
        self.assertEqual(len(sender.calls), 2)

        # Third poll does not re-send.
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(len(sender.calls), 2)


if __name__ == "__main__":
    unittest.main()
