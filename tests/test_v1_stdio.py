"""Run real MCP stdio subprocesses against a disposable HTTP Hub, without external models."""
from __future__ import annotations

import asyncio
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
from meowteam.v1.mcp_v1 import CockpitHubClient


MODEL = "gemini-neon"


def register(client, owner, session, role, *, model=MODEL, permissions=(), client_app="antigravity"):
    headers = {"Authorization": f"Bearer {owner}"}
    identity = {"client_app": client_app, "model_id": model, "session_id": session}
    issued = client.post(
        "/api/v1/cockpit/mcp/bindings", headers=headers, json={**identity, "ttl_seconds": 3600}
    )
    issued.raise_for_status()
    binding = issued.json()
    reg = client.post("/api/hub/org/members", headers=headers, json={
        "member_id": session, "name": session, "provider": "openai" if client_app == "chatgpt" else client_app, "role": role,
        "group_id": "meowai", "mcp_binding_id": binding["binding_id"],
        "client_kind": identity["client_app"], "model": model, "session_id": session,
        "permissions": list(permissions),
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
            [sys.executable, "-m", "meowteam.v1.mcp_v1", "--client", binding["client_app"],
             "--model", binding["model_id"], "--session-id", session, "--port", str(port),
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
    def test_timer_preserves_member_busy_state_without_replaying_usage(self):
        with isolated_hub() as (_, client, owner):
            worker = register(client, owner, "worker", "implementer")
            hub = CockpitHubClient(client_app="antigravity", default_model=MODEL, session_id="worker",
                                   token=worker["mcp_token"], port=client.base_url.port)
            self.assertEqual(hub.keepalive_body()["live_status"], "IDLE")
            body = {**hub.keepalive_body(), "live_status": "RUNNING_TOOL", "activity": "正在核对路由"}
            asyncio.run(hub.request("cockpit/mcp/heartbeat", method="POST", body={**body, "input_tokens": 80}))
            self.assertEqual(hub.keepalive_body(), body)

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

    def test_pull_readonly_from_registration_to_leader_result_without_direct_session_setup(self):
        with isolated_hub() as (app, client, owner):
            port = client.base_url.port
            leader = register(client, owner, "leader", "leader")
            worker = register(client, owner, "inspector", "implementer",
                              model="gemini-hydrogen", permissions=["mcp:readonly"])
            # Only the account/quota source is synthetic. Every task action below goes over stdio.
            app.state.v1_engine.set_pool_state(pool_id="gemini", availability="AVAILABLE")
            with stdio(port, leader, "leader") as lead, stdio(port, worker, "inspector") as dev:
                dev.call("cockpit_heartbeat", live_status="IDLE")
                lead.call("v1_get_subscriptions")
                task = lead.call("v1_create_task", objective="核对任务路由", task_kind="repo_scan",
                                 lane="L0_READONLY", acceptance_criteria=["标注源文件和行号"],
                                 in_scope_paths=["meowteam/v1"], base_sha="a" * 40)
                target, = lead.call("v1_list_readonly_members")["members"]
                self.assertEqual(target["member_id"], "inspector")
                self.assertTrue(target["ready"])
                assignment = dict(task_id=task["task_id"], revision=task["updated_at"],
                                  member_id=target["member_id"], binding_id=target["binding_id"],
                                  model=target["model"], idempotency_key="review-source-01")
                dev.call("v1_assign_readonly", denied="403", **assignment)
                sent = lead.call("v1_assign_readonly", **assignment)
                self.assertEqual(sent["outcome"], "ACCEPTED")
                self.assertEqual(sent["attempt"]["status"], "DISPATCHING")
                replay = lead.call("v1_assign_readonly", **assignment)
                self.assertEqual(replay["outcome"], "ALREADY_ACCEPTED")
                self.assertEqual(lead.call("v1_my_assignments")["assignments"], [])
                item, = dev.call("v1_my_assignments")["assignments"]
                self.assertEqual(item["task"]["in_scope_paths"], ["meowteam/v1"])
                self.assertEqual(item["attempt"]["attempt_id"], sent["attempt"]["attempt_id"])
                keys = {k: item["attempt"][k] for k in ("task_id", "attempt_id", "dispatch_id")}
                ack = dict(**keys, report_id="claim-1", event_type="ACCEPTED")
                done = dict(**keys, report_id="result-1", event_type="COMPLETED_READONLY",
                            payload={"summary": "路由定义可查", "checked_sha": "a" * 40},
                            evidence_ref="meowteam/v1/hub_routes.py:129")
                dev.call("v1_submit_report", denied="409", **done)
                self.assertEqual(dev.call("v1_submit_report", **ack)["outcome"], "RECORDED")
                self.assertEqual(dev.call("v1_submit_report", **ack)["outcome"], "DUPLICATE")
                dev.call("v1_submit_report", denied="409", **{**ack, "report_id": "second-claim"})
                dev.call("v1_submit_report", denied="403", **keys, report_id="write",
                         event_type="SUBMITTED", commit_sha="b" * 40)
                dev.call("v1_submit_report", denied="409",
                         **{**done, "payload": {"summary": "错误基线", "checked_sha": "b" * 40}})
                self.assertEqual(dev.call("v1_submit_report", **done)["outcome"], "RECORDED")
                self.assertEqual(dev.call("v1_submit_report", **done)["outcome"], "DUPLICATE")
                self.assertFalse(dev.call("v1_my_assignments")["assignments"])
                settled = lead.call("v1_await_pipeline", task_ids=[task["task_id"]], timeout_s=1.0)
                self.assertEqual(settled["tasks"][task["task_id"]]["settled_reason"], "COMPLETED_READONLY")
                detail = lead.call("v1_get_task", task_id=task["task_id"])
                self.assertEqual(detail["task"]["status"], "OPEN")
                self.assertIsNone(detail["task"]["verified_commit_sha"])
                self.assertEqual(detail["events"][-1]["payload_summary"]["summary"], "路由定义可查")
                self.assertEqual(detail["events"][-1]["evidence_ref"], done["evidence_ref"])
