import tempfile, unittest
from pathlib import Path
from dispatch_core import Board
from run_board import NeonBridge

class P103AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1_700_000_000.0
        self.clock = lambda: self.now

    def test_p0_upstream_queued_must_not_redispatch(self):
        b = Board(Path(self.tmp.name) / "live.sqlite", live=True, live_session="fixed", clock=self.clock)
        b.set_quota("gemini-4-neon", 80, "Owner observation")
        b.enqueue({"id": "j1", "project": "neon-pilot", "task": "t1", "role": "worker", "objective": "synth"})
        bridge = object.__new__(NeonBridge)
        posts = []
        def call(path, data=None):
            if data is not None:
                posts.append(data)
                return {"task_id": "b" * 32}
            return {"status": "queued", "report": None}
        bridge.call = call
        bridge.tick(b)  # 第一次投递并 adopt
        bridge.tick(b)  # 上游仍 queued，sync 后绝不能重复 POST
        self.assertEqual(len(posts), 1, "P0 回归：上游 queued 导致重复派单")

    def test_p1_older_sending_unknown_beyond_limit_20_still_recovers(self):
        b = Board(Path(self.tmp.name) / "live20.sqlite", live=True, live_session="fixed", clock=self.clock)
        b.set_quota("gemini-4-neon", 80, "Owner observation")
        for i in range(25):
            self.now += 1
            b.enqueue({"id": f"k{i}", "project": "neon-pilot", "task": "t1", "role": "worker", "objective": f"o{i}"})
        first = b.next_live()  # k0 -> sending_unknown
        self.assertEqual(first["id"], "k0")
        bridge = object.__new__(NeonBridge)
        remote = {"task_id": "c" * 32, "objective": bridge.marker("k0") + "o0", "assignee": "gemini-neon"}
        def call(path, data=None):
            if "limit" in path:
                return {"tasks": [remote]}
            if data is not None:
                return {"task_id": "d" * 32}
            return {"status": "review", "report": {"summary": "ok"}}
        bridge.call = call
        bridge.tick(b)
        with b.tx() as c:
            row = c.execute("SELECT state, upstream FROM jobs WHERE id='k0'").fetchone()
        self.assertEqual(row["upstream"], "c" * 32, "P1 回归：超过 20 条后旧 sending_unknown 失联")

    def test_live_quota_expires_after_10min_and_claude_cannot_bypass(self):
        b = Board(Path(self.tmp.name) / "q.sqlite", live=True, live_session="fixed", clock=self.clock)
        b.set_quota("gemini-4-neon", 50, "Owner observation")
        req = {"project": "neon-pilot", "task": "t1", "role": "worker"}
        self.assertEqual(b.route(req)["kind"], "reuse")
        self.now += 601
        self.assertEqual(b.route(req)["reason"], "QUOTA_UNKNOWN")
        # Demo 模式下角色改为 Claude + 伪造 owner_approved 均不可绕过
        demo = Board(Path(self.tmp.name) / "demo.sqlite", clock=self.clock)
        demo.set_role("worker", "claude-sonnet-5-5", "medium")
        self.assertEqual(
            demo.route({"project": "demo", "task": "t1", "role": "worker", "owner_approved": True})["reason"],
            "APPROVAL_PENDING",
        )

    def test_auto_new_reuse_boundaries(self):
        b = Board(Path(self.tmp.name) / "b.sqlite", clock=self.clock)
        self.assertEqual(b.route({"project": "demo", "task": "t1", "role": "worker", "mode": "new", "session_id": "s1"})["reason"], "UNEXPECTED_SESSION")
        self.assertEqual(b.route({"project": "demo", "task": "t1", "role": "worker", "mode": "reuse"})["reason"], "SESSION_REQUIRED")
        self.assertEqual(b.route({"project": "demo", "task": "t1", "role": "worker", "mode": "reuse", "session_id": "missing"})["reason"], "SESSION_NOT_COMPATIBLE")