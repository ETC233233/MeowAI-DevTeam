"""Unified V1 MCP stdio server connecting Antigravity, ChatGPT, and DeepSeek Harness to 8770.

Usage:
    set MEOW_COCKPIT_TOKEN=<owner-or-bridge-token>
    python -m meowteam.v1.mcp_v1 --client chatgpt --model gpt-6.2-sol --port 8770
"""
from __future__ import annotations

import argparse
import os
from typing import Any

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


class CockpitHubClient:
    """Loopback same-origin HTTP client for the 8770 V1 Cockpit & Control Engine."""

    def __init__(self, *, client_app: str, default_model: str, token: str, port: int = 8770) -> None:
        if not 1024 <= int(port) <= 65535:
            raise ValueError("Invalid port")
        if not token or not token.isascii():
            raise ValueError("MEOW_COCKPIT_TOKEN must be a non-empty ASCII string")
        self.client_app = client_app.strip()
        self.default_model = default_model.strip()
        self.token = token.strip()
        self.origin = f"http://127.0.0.1:{port}"
        self.base_url = f"{self.origin}/api/v1"

    async def request(self, path: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Origin": self.origin,
        }
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=headers,
                timeout=15.0,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                res = await client.request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise ToolError(f"无法连接本地 MeowAI 8770 平台：{exc}") from exc
        data = res.json() if res.content else {}
        if not res.is_success:
            detail = data.get("detail") or data.get("code") or f"HTTP {res.status_code}"
            raise ToolError(f"MeowAI 平台拒绝请求（HTTP {res.status_code}）：{detail}")
        return data


def build_v1_mcp(hub: CockpitHubClient) -> MCPServer:
    mcp = MCPServer(
        f"meowai-cockpit-{hub.client_app}",
        version="2.0",
        log_level="WARNING",
        instructions=(
            "Connect this local AI client to MeowAI DevTeam 8770 Live Model Cockpit. "
            "Use cockpit_heartbeat to report live status, cockpit_poll_inbox to read user messages "
            "sent from the 8770 workbench, and cockpit_push_message to stream your replies or tool calls back."
        ),
    )

    @mcp.tool(annotations=WRITE)
    async def cockpit_heartbeat(
        live_status: str = "IDLE",
        activity: str = "",
        model_id: str = "",
        active_conversation_id: str = "",
        observed_model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> dict[str, Any]:
        """Report this client's real live status (IDLE / THINKING / RUNNING_TOOL / WAITING_USER / ACTIVE) to 8770."""
        return await hub.request(
            "cockpit/mcp/heartbeat",
            method="POST",
            body={
                "model_id": model_id or hub.default_model,
                "client_app": hub.client_app,
                "live_status": live_status,
                "activity": activity,
                "active_conversation_id": active_conversation_id,
                "observed_model": observed_model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )

    @mcp.tool(annotations=WRITE)
    async def cockpit_poll_inbox(model_id: str = "", limit: int = 10) -> dict[str, Any]:
        """Fetch pending messages sent to this model from the 8770 workbench Cockpit."""
        return await hub.request(
            "cockpit/mcp/poll",
            method="POST",
            body={
                "model_id": model_id or hub.default_model,
                "client_app": hub.client_app,
                "limit": limit,
            },
        )

    @mcp.tool(annotations=WRITE)
    async def cockpit_push_message(
        content: str,
        role: str = "assistant",
        thinking: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        model_id: str = "",
        conversation_id: str = "",
    ) -> dict[str, Any]:
        """Push an assistant reply, thinking summary, or tool execution update into the 8770 Cockpit live feed."""
        return await hub.request(
            "cockpit/mcp/message",
            method="POST",
            body={
                "model_id": model_id or hub.default_model,
                "client_app": hub.client_app,
                "role": role,
                "content": content,
                "thinking": thinking,
                "tool_calls": tool_calls or [],
                "conversation_id": conversation_id,
                "sender": model_id or hub.default_model,
            },
        )

    @mcp.tool(annotations=READ)
    async def v1_list_tasks(status: str | None = None, limit: int = 25) -> dict[str, Any]:
        """List V1 verifiable engineering tasks from the 8770 control engine."""
        qs = f"?limit={limit}" + (f"&status={status}" if status else "")
        return await hub.request(f"engine/tasks{qs}")

    @mcp.tool(annotations=READ)
    async def v1_get_task(task_id: str) -> dict[str, Any]:
        """Get full V1 task detail, attempts, sessions, and verification audit events."""
        return await hub.request(f"engine/tasks/{task_id}")

    @mcp.tool(annotations=WRITE)
    async def v1_submit_report(
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        report_id: str,
        event_type: str = "SUBMITTED",
        commit_sha: str | None = None,
        summary: str = "",
    ) -> dict[str, Any]:
        """Submit a structured attempt progress/completion report (with commit_sha) to 8770."""
        return await hub.request(
            "engine/reports",
            method="POST",
            body={
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "report_id": report_id,
                "event_type": event_type,
                "commit_sha": commit_sha,
                "payload": {"summary": summary},
            },
        )

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MeowAI V1 Unified Cockpit MCP stdio server.")
    parser.add_argument("--client", required=True, choices=("antigravity", "chatgpt", "deepseek_harness"))
    parser.add_argument("--model", required=True, help="Default model_id (e.g. gemini-neon, gpt-6.2-sol, deepseek-v4.1-flash-1017)")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    token = os.environ.get("MEOW_COCKPIT_TOKEN", "").strip()
    if not token:
        parser.error("Set MEOW_COCKPIT_TOKEN before starting meowteam.v1.mcp_v1")
    hub = CockpitHubClient(client_app=args.client, default_model=args.model, token=token, port=args.port)
    build_v1_mcp(hub).run(transport="stdio")


if __name__ == "__main__":
    main()
