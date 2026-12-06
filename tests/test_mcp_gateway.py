import asyncio
import json
import secrets
import socket
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread

import uvicorn

from meowteam.protocol import ROLES, Config
from meowteam.quota_center import write_signed_observations
from meowteam.server import build_app

TEST_COLLECTOR_SECRET = b"test-only-mcp-collector-secret"

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.server import MCPServer
except ImportError:
    MCPServer = None


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(MCPServer is None, "Install requirements-mcp.txt for MCP integration tests")
class McpGatewayTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        now_iso = datetime.now(timezone.utc).isoformat()
        write_signed_observations(root / "quota_observations.json", {
            "work_codex": {"checked_at": now_iso, "source": "collector:openai_usage", "five_hour_pct": 80, "weekly_pct": 80},
            "deepseek": {
                "checked_at": now_iso,
                "source": "collector:deepseek_wallet",
                "currency": "CNY",
                "balance_cny": "50.0",
                "today_cny": "0.0",
                "account_binding": {"api_account_id": "ds-test-acct"},
            },
            "gemini": {"checked_at": now_iso, "source": "collector:antigravity_usage", "five_hour_pct": 80, "weekly_pct": 80},
        }, TEST_COLLECTOR_SECRET)
        self.tokens_path = root / "roles.local.json"
        previous = {role: secrets.token_urlsafe(32) for role in ROLES if role != "codex"}
        self.tokens_path.write_text(json.dumps(previous), encoding="utf-8")
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            build_app(
                root, Config(mode="bridge"), port=self.port,
                budget_config={"targets": {"work_codex": True}, "assignees": {"codex": True}},
                collector_secret=TEST_COLLECTOR_SECRET,
            ),
            log_level="error",
            access_log=False,
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "Platform did not shut down")

        self.addCleanup(stop)
        for _ in range(100):
            if server.started:
                break
            if not thread.is_alive():
                self.fail("Local platform startup failed")
            time.sleep(0.05)
        else:
            self.fail("Local platform startup timed out")
        self.tokens = json.loads(self.tokens_path.read_text(encoding="utf-8"))
        self.assertEqual(set(self.tokens), set(ROLES))
        self.assertTrue(all(self.tokens[role] == token for role, token in previous.items()))

    @asynccontextmanager
    async def session(self, role, *, token_role=None):
        spec = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(ROOT / "Mcp-MeowAI.py"), "--role", role, "--port", str(self.port)],
            env={"MEOWTEAM_MCP_TOKEN": self.tokens[token_role or role]},
        )
        async with stdio_client(spec) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    async def call(self, client, name, data=None):
        result = await client.call_tool(name, data, read_timeout_seconds=8)
        self.assertFalse(result.is_error, result.content)
        self.assertIsInstance(result.structured_content, dict)
        return result.structured_content

    def test_coordinator_and_agent_exchange_over_stdio_mcp(self):
        async def scenario():
            async with self.session("leader") as dot, self.session("codex") as codex:
                names = {item.name for item in (await dot.list_tools()).tools}
                self.assertIn("create_task", names)
                self.assertNotIn("claim_task", names)
                names = {item.name for item in (await codex.list_tools()).tools}
                self.assertTrue({"claim_task", "submit_report", "request_decision"} <= names)
                self.assertTrue({"review_task", "create_task", "approve_merge"}.isdisjoint(names))
                created = await self.call(dot, "create_task", {"task": {
                    "objective": "MCP integration check", "context": "Synthetic test input",
                    "acceptance_criteria": ["Check report submission"], "assignee": "codex",
                }})
                self.assertEqual(created["status"], "queued")
                task_id = created["task_id"]
                claimed = await self.call(codex, "claim_task")
                run_id = claimed["run_id"]
                self.assertEqual(claimed["task"]["task_id"], task_id)
                self.assertEqual(await self.call(codex, "claim_task"), {"claimed": False})

                pending = await self.call(codex, "request_decision", {
                    "task_id": task_id, "run_id": run_id,
                    "request": {"question": "Which synthetic marker?", "options": ["A", "B"]},
                })
                self.assertEqual(pending["status"], "waiting_leader")
                await self.call(dot, "answer_decision", {
                    "task_id": task_id, "request_id": pending["pending_decision"]["request_id"],
                    "answer": "Use marker B",
                })
                resumed = await self.call(codex, "claim_task")
                self.assertNotEqual(resumed["run_id"], run_id)
                self.assertEqual(resumed["task"]["decisions"][0]["answer"], "Use marker B")
                body = {
                    "task_id": task_id, "run_id": resumed["run_id"], "summary": "Marker B processed",
                    "findings": [{"criterion": "Check report submission", "result": "passed",
                                  "detail": "Synthetic marker verified"}],
                }
                async with self.session("deepseek") as other:
                    rejected = await other.call_tool("submit_report", body)
                    self.assertTrue(rejected.is_error)
                self.assertEqual((await self.call(codex, "submit_report", body))["status"], "review")
                final = await self.call(dot, "review_task", {
                    "task_id": task_id, "approve": True, "reason": "Checked the report",
                })
                self.assertEqual(final["status"], "accepted")
                self.assertIsNone(final["merge_authorization"])
                log = await self.call(dot, "get_events", {"task_id": task_id})
                self.assertEqual(log["events"][-1]["type"], "review.verdict")
                report_event = next(row for row in log["events"] if row["type"] == "report.submitted")
                self.assertEqual(report_event["sender"], "codex")

        asyncio.run(scenario())

    def test_tool_server_cannot_use_another_roles_token(self):
        async def scenario():
            async with self.session("leader", token_role="owner") as client:
                result = await client.call_tool("list_tasks")
                self.assertTrue(result.is_error)
                self.assertIn("does not match", str(result.content))

        asyncio.run(scenario())
