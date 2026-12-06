import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

try:
    from meowteam.mcp_gateway import Platform, register_agent
    MCP_AVAILABLE = True
except ImportError:
    Platform = None
    register_agent = None
    MCP_AVAILABLE = False
from meowteam.protocol import Config, TaskInput, Verdict
from meowteam.server import build_app
from meowteam.store import Store


class ExactClaimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(directory / "test.sqlite3")
        self.app = build_app(directory, Config(mode="bridge"), port=8766)
        self.app.state.tokens = {"codex": "test-codex", "claude": "test-claude"}
        self.app.state.store = self.store
        self.app.state.runner = SimpleNamespace(prepare=AsyncMock(side_effect=lambda task, _: task))
        self.transport = httpx.ASGITransport(app=self.app)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=self.transport, base_url="http://127.0.0.1:8766/api/v1/",
        ))

    def create(self, assignee="codex", **kwargs):
        return self.store.create("leader", TaskInput(
            objective="claim test", context="offline", acceptance_criteria=["claim"],
            assignee=assignee, **kwargs,
        ))["task_id"]

    async def claim(self, task_id=None, *, role="codex"):
        options = {} if task_id is None else {"json": {"task_id": task_id}}
        return await self.client.post(
            "agent/claim", headers={"Authorization": f"Bearer test-{role}"}, **options,
        )

    @unittest.skipUnless(MCP_AVAILABLE, "mcp package not installed")
    async def test_exact_mcp_tool_then_legacy_mcp_tool(self):
        first = self.create()
        second = self.create()
        registered = {}

        def tool(**_):
            def register(function):
                registered[function.__name__] = function
                return function
            return register

        platform = Platform("codex", "test-codex", 8766)
        register_agent(SimpleNamespace(tool=tool), platform)
        original_client = httpx.AsyncClient
        with patch("meowteam.mcp_gateway.httpx.AsyncClient", side_effect=lambda **kwargs:
                   original_client(transport=self.transport, **kwargs)):
            exact = await registered["claim_task"](task_id=second)
            duplicate = await registered["claim_task"](task_id=second)
            legacy = await registered["claim_task"]()
        self.assertEqual(exact["task"]["task_id"], second)
        self.assertEqual(duplicate, {"claimed": False})
        self.assertEqual(legacy["task"]["task_id"], first)

    async def test_ineligible_id_never_falls_back(self):
        fallback = self.create()
        foreign = self.create("deepseek")
        pending = self.create(risk="medium")
        for task_id in (foreign, pending, "0" * 32):
            with self.subTest(task_id=task_id):
                self.assertEqual((await self.claim(task_id)).status_code, 204)
        self.assertEqual((await self.claim("invalid")).status_code, 422)
        self.app.state.runner.prepare.assert_not_awaited()
        self.assertEqual(self.store.get("codex", fallback)["attempts"], 0)
        self.assertEqual(self.store.get("deepseek", foreign)["status"], "queued")
        self.assertEqual(self.store.get("codex", pending)["status"], "pending_owner")

    async def test_concurrent_exact_claim_and_retry_take_only_one_task(self):
        other = self.create()
        target = self.create()
        barrier = threading.Barrier(2, timeout=5)
        claim = self.store.claim

        def synchronized_claim(*args, **kwargs):
            barrier.wait()
            return claim(*args, **kwargs)

        with patch.object(self.store, "claim", side_effect=synchronized_claim):
            pair = await asyncio.gather(self.claim(target), self.claim(target))
        self.assertEqual(sorted(response.status_code for response in pair), [200, 204])
        winner = next(response for response in pair if response.status_code == 200)
        self.assertEqual(winner.json()["task"]["task_id"], target)
        self.assertEqual((await self.claim(target)).status_code, 204)
        self.app.state.runner.prepare.assert_awaited_once()
        self.assertEqual(self.store.get("codex", target)["attempts"], 1)
        self.assertEqual(self.store.get("codex", other)["status"], "queued")
        self.assertEqual(self.store.get("codex", other)["attempts"], 0)
        events = self.store.events("codex", 0, 100, target)["events"]
        claims = [event for event in events if event["type"] == "run.claimed"]
        self.assertEqual([event["payload"]["run_id"] for event in claims], [winner.json()["run_id"]])

    async def test_claude_claim_requires_owner_approval(self):
        target = self.create("claude", complex_engineering=True)
        self.assertEqual((await self.claim(target, role="claude")).status_code, 204)
        self.store.verdict("owner", target, "execution", Verdict(approve=True, reason="approved"))
        self.assertEqual((await self.claim(target)).status_code, 204)
        result = await self.claim(target, role="claude")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["task"]["task_id"], target)
