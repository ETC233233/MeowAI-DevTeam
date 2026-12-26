"""Run real MCP stdio subprocesses against a disposable HTTP Hub, without external models."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest

from loopback_hub import isolated_hub


MODEL = "gemini-neon"


def register(client, owner, session, role):
    headers = {"Authorization": f"Bearer {owner}"}
    identity = {"client_app": "antigravity", "model_id": MODEL, "session_id": session}
    issued = client.post(
        "/api/v1/cockpit/mcp/bindings", headers=headers, json={**identity, "ttl_seconds": 3600}
    )
    issued.raise_for_status()
    binding = issued.json()
    reg = client.post("/api/hub/org/members", headers=headers, json={
        "member_id": session, "name": session, "provider": "antigravity", "role": role,
        "group_id": "meowai", "mcp_binding_id": binding["binding_id"],
        "client_kind": identity["client_app"], "model": MODEL, "session_id": session,
    })
    reg.raise_for_status()
    return binding


class Wire:
    """Minimal JSON-RPC client independent of the installed MCP SDK version."""
    def __init__(self, process):
        self.process = process
        self.responses = queue.Queue()
        self.counter = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.responses.put(line)
        self.responses.put(None)

    def rpc(self, method, params=None, *, notify=False):
        self.counter += 1
        request = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            request["id"] = self.counter
        self.process.stdin.write(json.dumps(request).encode() + b"\n")
        self.process.stdin.flush()
        if notify:
            return
        while True:
            line = self.responses.get(timeout=25)
            if line is None:
                raise RuntimeError("MCP server exited before responding")
            reply = json.loads(line)
            if "id" not in reply and reply.get("method", "").startswith("notifications/"):
                continue
            if reply.get("id") != self.counter or "error" in reply:
                raise AssertionError(f"Unexpected response to {method}: {reply.get('error')}")
            return reply["result"]

    def call(self, name, *, denied=None, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            message = result["content"][0]["text"]
            if denied and denied in message:
                return
            raise AssertionError(f"{name}: {message}")
        if denied:
            raise AssertionError(f"{name} unexpectedly succeeded")
        if "structuredContent" in result:
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])


@contextmanager
def stdio(port, binding, session):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "client.token"
        path.write_text(binding["mcp_token"], encoding="utf-8")
        path.chmod(0o600)
        with subprocess.Popen(
            [sys.executable, "-m", "meowteam.v1.mcp_v1", "--client", "antigravity",
             "--model", MODEL, "--session-id", session, "--port", str(port),
             "--token-file", str(path)],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONUTF8": "1"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as proc:
            wire = Wire(proc)
            try:
                result = wire.rpc("initialize", {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "meowai-local-test", "version": "1"},
                })
                if "tools" not in result["capabilities"]:
                    raise AssertionError("Server did not advertise MCP tools")
                wire.rpc("notifications/initialized", notify=True)
                yield wire
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                wire.reader.join(timeout=5)
                if proc.returncode != 0:
                    raise AssertionError(f"MCP subprocess exited with {proc.returncode}")


class StdioTests(unittest.TestCase):
    def test_leader_and_member_over_stdio(self):
        with isolated_hub() as (app, client, owner):
            eng = app.state.v1_engine
            leader = register(client, owner, "stdio-leader", "leader")
            worker = register(client, owner, "stdio-worker", "implementer")
            port = client.base_url.port
            with stdio(port, leader, "stdio-leader") as lead, stdio(port, worker, "stdio-worker") as dev:
                tools = {tool["name"]: tool for tool in lead.rpc("tools/list")["tools"]}
                self.assertFalse(tools["v1_dispatch_task"]["annotations"]["readOnlyHint"])
                self.assertIn("idempotency_key", tools["v1_create_task"]["inputSchema"]["properties"])
                dev.call("cockpit_heartbeat", live_status="ACTIVE", activity="读取任务")
                dev.call("v1_create_task", denied="403", objective="无授权，不得建单")
                self.assertTrue(lead.call("v1_get_subscriptions")["advice"]["advisory_only"])
                request = dict(objective="只读检查路由", idempotency_key="stdio-create-01", lane="L0_READONLY")
                task = lead.call("v1_create_task", **request)
                task_id = task["task_id"]
                retry = lead.call("v1_create_task", **request)
                self.assertEqual(retry["task_id"], task_id)
                self.assertTrue(retry["creation_replayed"])
                self.assertEqual(dev.call("v1_list_tasks")["tasks"][0]["task_id"], task_id)

                # Isolated, synthetic capacity and session. No platform or AI calls.
                eng.set_pool_state(pool_id="gemini", availability="AVAILABLE")
                sess = eng.bind_session(
                    adapter_id="antigravity-mcp", provider_account_ref="test",
                    external_session_ref="stdio-worker", trust_level="L2",
                    requested_model=MODEL, requested_effort="high", verification_basis="test:stdio",
                )
                dispatch = dict(task_id=task_id, session_id=sess["session_id"], model=MODEL,
                                idempotency_key="stdio-dispatch-01")
                attempt = lead.call("v1_dispatch_task", **dispatch)["attempt"]
                replay = lead.call("v1_dispatch_task", **dispatch)
                self.assertEqual(replay["attempt"]["dispatch_id"], attempt["dispatch_id"])
                identity = {key: attempt[key] for key in ("task_id", "attempt_id", "dispatch_id")}
                progress = dict(**identity, report_id="stdio-progress", event_type="PROGRESS",
                                payload={"note": "已核对范围"})
                lead.call("v1_submit_report", denied="403", **progress)
                self.assertEqual(dev.call("v1_submit_report", **progress)["outcome"], "RECORDED")
                client.delete(
                    f"/api/v1/cockpit/mcp/bindings/{worker['binding_id']}",
                    headers={"Authorization": f"Bearer {owner}"},
                ).raise_for_status()
                dev.call("v1_submit_report", denied="403", **{**progress, "report_id": "revoked"})
                dev.call("v1_get_task", denied="403", task_id=task_id)
