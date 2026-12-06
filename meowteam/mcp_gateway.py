"""Role-bound MCP tools for the local MeowAI task API."""

import argparse
import os
from typing import Annotated, Any

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .protocol import (
    AGENTS, Agent, Ask, DecisionRequest, Finding, Identifier, LongText, Report, ShortText, TaskInput,
)


Limit = Annotated[int, Field(ge=1, le=100)]
Cursor = Annotated[int, Field(ge=0, le=2**63 - 1)]
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


class Platform:
    def __init__(self, role, token, port):
        if role not in ("leader", *AGENTS):
            raise ValueError("MCP role is not permitted")
        if not 1024 <= port <= 65535:
            raise ValueError("Invalid port")
        self.role = role
        self.token = token
        self.base_url = f"http://127.0.0.1:{port}/api/v1"

    async def request(self, path, *, method="GET", body=None, params=None):
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url, headers={"Authorization": f"Bearer {self.token}"},
                timeout=12, trust_env=False, follow_redirects=False,
            ) as client:
                identity = await client.get("me")
                if identity.status_code != 200:
                    raise ToolError("The platform rejected the plugin credentials")
                session = identity.json()
                if session.get("role") != self.role:
                    raise ToolError("The platform token does not match this plugin role")
                if session.get("mode") != "bridge":
                    raise ToolError("Start the platform with config.plugin.json for MCP")
                response = await client.request(method, path, json=body, params=params)
        except httpx.HTTPError as exc:
            raise ToolError("Local platform unavailable or timed out") from exc
        if response.status_code == 204:
            return {"claimed": False}
        if not response.is_success:
            content = response.json()
            raise ToolError(f"Platform HTTP {response.status_code}: {content.get('detail', 'request failed')}")
        return response.json()


def build_mcp(platform):
    mcp = MCPServer(
        f"meowai-{platform.role}", version="1.0", log_level="WARNING",
        instructions=(
            "Exchange MeowAI tasks and reports. Agent tools act on tasks assigned to this role. "
            "To resume after a decision, claim the task again and use the new run_id. "
            "The platform is a record of work and does not execute commands from a report."
        ),
    )

    @mcp.tool(annotations=READ)
    async def list_tasks(limit: Limit = 25, before: Cursor | None = None) -> dict[str, Any]:
        """List tasks visible to the plugin's role. Use next_before to page."""
        params = {"limit": limit}
        if before is not None:
            params["before"] = before
        return await platform.request("tasks", params=params)

    @mcp.tool(annotations=READ)
    async def get_task(task_id: Identifier) -> dict[str, Any]:
        """Read the task, decision history, and structured report."""
        return await platform.request(f"tasks/{task_id}")

    @mcp.tool(annotations=READ)
    async def get_events(
        after: Cursor = 0, limit: Limit = 50, task_id: Identifier | None = None,
    ) -> dict[str, Any]:
        """Read visible audit events. Use next_after to track new messages."""
        path = "events" if task_id is None else f"tasks/{task_id}/events"
        return await platform.request(path, params={"after": after, "limit": limit})

    if platform.role == "leader":
        register_coordinator(mcp, platform)
    else:
        register_agent(mcp, platform)
    return mcp


def register_coordinator(mcp, platform):
    @mcp.tool(annotations=WRITE)
    async def create_task(task: TaskInput) -> dict[str, Any]:
        """Assign work to Codex, DeepSeek, Gemini, or Claude as the coordinator."""
        return await platform.request("tasks", method="POST", body=task.model_dump(mode="json"))

    @mcp.tool(annotations=WRITE)
    async def answer_decision(task_id: Identifier, request_id: Identifier, answer: LongText) -> dict[str, Any]:
        """Answer a current decision request and return the task to the queue."""
        return await platform.request(
            f"tasks/{task_id}/decision", method="POST", body={"request_id": request_id, "answer": answer},
        )

    @mcp.tool(annotations=WRITE)
    async def review_task(task_id: Identifier, approve: bool, reason: ShortText) -> dict[str, Any]:
        """Record the coordinator's acceptance decision. This cannot authorize a merge."""
        return await platform.request(
            f"tasks/{task_id}/verdict/review", method="POST", body={"approve": approve, "reason": reason},
        )


def register_agent(mcp, platform):
    async def submit(task_id, run_id, outcome):
        return await platform.request(
            f"agent/tasks/{task_id}/outcome", method="POST",
            body={"run_id": run_id, "outcome": outcome.model_dump(mode="json")},
        )

    @mcp.tool(annotations=WRITE)
    async def claim_task(task_id: Identifier | None = None) -> dict[str, Any]:
        """Claim an assigned queued task by ID, or the next assigned task if omitted."""
        body = None if task_id is None else {"task_id": task_id}
        return await platform.request("agent/claim", method="POST", body=body)

    @mcp.tool(annotations=WRITE)
    async def request_decision(
        task_id: Identifier, run_id: Identifier, request: DecisionRequest,
    ) -> dict[str, Any]:
        """Pause the current run and ask Dot one decision question."""
        return await submit(task_id, run_id, Ask(kind="decision_request", request=request))

    @mcp.tool(annotations=WRITE)
    async def submit_report(
        task_id: Identifier, run_id: Identifier, summary: LongText, findings: list[Finding],
        agent_evidence: list[ShortText] | None = None, limitations: list[ShortText] | None = None,
        suggested_assignee: Agent | None = None,
    ) -> dict[str, Any]:
        """Submit one finding per acceptance criterion, in task order."""
        report = Report(
            kind="report", summary=summary, findings=findings, agent_evidence=agent_evidence or [],
            limitations=limitations or [], suggested_assignee=suggested_assignee,
        )
        return await submit(task_id, run_id, report)


def main():
    parser = argparse.ArgumentParser(description="Run one MeowAI role as an MCP stdio server.")
    parser.add_argument("--role", required=True, choices=("leader", *AGENTS))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    token = os.environ.get("MEOWTEAM_MCP_TOKEN", "")
    if not token or not token.isascii():
        parser.error("Set MEOWTEAM_MCP_TOKEN for the chosen role before starting the server.")
    build_mcp(Platform(args.role, token, args.port)).run(transport="stdio")


if __name__ == "__main__":
    main()
