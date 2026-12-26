"""Unified V1 Scoped MCP stdio server connecting Antigravity, ChatGPT, and DeepSeek Harness to 8770.

Every instance uses a dedicated client+model+session bound token (`MEOW_COCKPIT_TOKEN`),
leases messages on poll, explicitly confirms delivery with `cockpit_ack_message`,
supports disconnect re-fetch by original `message_id`, and NEVER collects or sends raw `thinking`.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import httpx
import mcp.server
if hasattr(mcp.server, "MCPServer"):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    SERVER_OPTIONS = {"version": "2.1"}
else:
    from mcp.server.fastmcp import FastMCP as MCPServer
    from mcp.server.fastmcp.exceptions import ToolError
    SERVER_OPTIONS = {}
from mcp.types import ToolAnnotations

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


class CockpitHubClient:
    """Loopback same-origin HTTP client bound to one (client_app, model_id, session_id)."""

    def __init__(
        self,
        *,
        client_app: str,
        default_model: str,
        session_id: str,
        token: str,
        port: int = 8770,
    ) -> None:
        if not 1024 <= int(port) <= 65535:
            raise ValueError("Invalid port")
        if not token or not token.isascii():
            raise ValueError("MEOW_COCKPIT_TOKEN must be a non-empty ASCII string")
        self.client_app = client_app.strip()
        self.default_model = default_model.strip()
        self.session_id = session_id.strip()
        self.token = token.strip()
        self.origin = f"http://127.0.0.1:{port}"
        self.base_url = f"{self.origin}/api/v1"
        self._presence = {"live_status": "IDLE", "activity": "MCP connected"}

    def keepalive_body(self) -> dict[str, Any]:
        """Do not overwrite explicit BUSY/WAITING states or replay token counts on timer ticks."""
        return {"client_app": self.client_app, "model_id": self.default_model,
                "session_id": self.session_id, **self._presence}

    async def request(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Origin": self.origin,
            **(extra_headers or {}),
        }
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=headers,
                timeout=timeout,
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
        if path == "cockpit/mcp/heartbeat" and body:
            self._presence = {k: body[k] for k in ("live_status", "activity", "observed_model") if k in body}
        return data


def build_v1_mcp(hub: CockpitHubClient) -> MCPServer:
    mcp = MCPServer(
        f"meowai-cockpit-{hub.client_app}",
        **SERVER_OPTIONS,
        log_level="WARNING",
        instructions=(
            "Scoped MeowAI 8770 Live Cockpit MCP bridge. "
            "Use v1_my_assignments for repo inspections. Check scope and send ACCEPTED before starting. "
            "Inbox messages and delivery acknowledgments do not authorize task execution. "
            "Poll inbox messages with cockpit_poll_inbox (returns LEASED messages with lease_id and any verified reply_target), "
            "confirm delivery via cockpit_ack_message(message_id, lease_id), "
            "reply directly back to a message's verified source session via cockpit_reply_to_source(reply_to_message_id, content), "
            "and push visible own-session replies/tool events via cockpit_push_message. Never send raw chain-of-thought."
        ),
    )

    @mcp.tool(annotations=WRITE)
    async def cockpit_heartbeat(
        live_status: str = "IDLE",
        activity: str = "",
        observed_model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> dict[str, Any]:
        """Report this bound session's live status (IDLE / ACTIVE / RUNNING_TOOL / WAITING_APPROVAL / WAITING_USER) and usage to 8770."""
        return await hub.request(
            "cockpit/mcp/heartbeat",
            method="POST",
            body={
                "client_app": hub.client_app,
                "model_id": hub.default_model,
                "session_id": hub.session_id,
                "live_status": live_status,
                "activity": activity,
                "observed_model": observed_model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )

    @mcp.tool(annotations=WRITE)
    async def cockpit_poll_inbox(
        limit: int = 10,
        lease_seconds: float = 30.0,
        message_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Lease pending messages for this bound session (or re-fetch un-acked messages by original message_ids)."""
        body: dict[str, Any] = {
            "client_app": hub.client_app,
            "model_id": hub.default_model,
            "session_id": hub.session_id,
            "limit": limit,
            "lease_seconds": lease_seconds,
        }
        if message_ids is not None:
            body["message_ids"] = message_ids
        return await hub.request("cockpit/mcp/poll", method="POST", body=body)

    @mcp.tool(annotations=WRITE)
    async def cockpit_ack_message(message_id: str, lease_id: str) -> dict[str, Any]:
        """Acknowledge a leased inbox message so 8770 marks it DELIVERED."""
        return await hub.request(
            "cockpit/mcp/ack",
            method="POST",
            body={
                "client_app": hub.client_app,
                "model_id": hub.default_model,
                "session_id": hub.session_id,
                "message_id": message_id,
                "lease_id": lease_id,
            },
        )

    @mcp.tool(annotations=WRITE)
    async def cockpit_push_message(
        content: str,
        role: str = "assistant",
        progress_summary: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> dict[str, Any]:
        """Push a visible reply, optional 1-2 sentence progress summary (what you're doing, found, next/blocker), or public tool event. Never send raw thinking."""
        return await hub.request(
            "cockpit/mcp/message",
            method="POST",
            body={
                "client_app": hub.client_app,
                "model_id": hub.default_model,
                "session_id": hub.session_id,
                "role": role,
                "content": content,
                "progress_summary": progress_summary,
                "tool_calls": tool_calls or [],
                "sender": hub.default_model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )

    @mcp.tool(annotations=WRITE)
    async def cockpit_reply_to_source(
        reply_to_message_id: str,
        content: str,
    ) -> dict[str, Any]:
        """Reply directly back to the server-verified source session of an inbox message (no manual conversation ID needed)."""
        return await hub.request(
            "cockpit/mcp/reply-to-source",
            method="POST",
            body={
                "client_app": hub.client_app,
                "model_id": hub.default_model,
                "session_id": hub.session_id,
                "reply_to_message_id": reply_to_message_id,
                "content": content,
                "sender": hub.default_model,
            },
        )

    @mcp.tool(annotations=READ)
    async def v1_get_subscriptions() -> dict[str, Any]:
        """Leader: check before planning. Compare models, shared pools, tiers, remaining windows
        and resets. Advice only. Respect approvals, budget, readiness and dispatch gates.
        Never count models in one pool as separate capacity or assume unknown tiers."""
        return await hub.request("engine/subscriptions")

    @mcp.tool(annotations=READ)
    async def v1_list_tasks(status: str | None = None, limit: int = 25) -> dict[str, Any]:
        """List V1 verifiable engineering tasks from the 8770 control engine."""
        qs = f"?limit={limit}" + (f"&status={status}" if status else "")
        return await hub.request(f"engine/tasks{qs}")

    @mcp.tool(annotations=READ)
    async def v1_get_task(task_id: str, after_seq: int | None = None) -> dict[str, Any]:
        """Get task details and the latest 100 audit events in chronological order.
        For older history, start with after_seq=0 and continue with the last returned seq.
        """
        query = "event_window=latest" if after_seq is None else f"after_seq={after_seq}"
        return await hub.request(f"engine/tasks/{task_id}?{query}")

    @mcp.tool(annotations=READ)
    async def v1_get_leader_brief() -> dict[str, Any]:
        """Get a compact (<1500 Token) structured battle snapshot for instant Leader takeover (lease, active tasks, ready_for_merge, escalations, pools)."""
        return await hub.request("engine/leader/brief")

    @mcp.tool(annotations=READ)
    async def v1_get_metrics(limit: int = 500) -> dict[str, Any]:
        """Get durable post-task performance metrics per model and (model, effort): first_pass_rate, rework_rate, silent_failure_rate, avg_duration_seconds."""
        clamped = max(1, min(int(limit), 2000))
        return await hub.request(f"engine/metrics?limit={clamped}")

    @mcp.tool(annotations=WRITE)
    async def v1_leader_lease(
        action: str = "status",
        epoch: int | None = None,
        ttl_seconds: float = 120.0,
        handoff_note: str = "",
    ) -> dict[str, Any]:
        """Manage the single active leader lease: action in ('status', 'acquire', 'heartbeat', 'release')."""
        clean = (action or "status").strip().lower()
        if clean == "status":
            return await hub.request("engine/leader/lease")
        if clean == "acquire":
            body: dict[str, Any] = {
                "holder_model_id": hub.default_model,
                "holder_client_app": hub.client_app,
                "holder_session_id": hub.session_id,
                "ttl_seconds": ttl_seconds,
                "handoff_note": handoff_note,
            }
            if epoch is not None:
                body["expected_epoch"] = epoch
            return await hub.request("engine/leader/lease/acquire", method="POST", body=body)
        if clean == "heartbeat":
            if epoch is None:
                return {"ok": False, "error": "heartbeat requires current epoch"}
            return await hub.request(
                "engine/leader/lease/heartbeat",
                method="POST",
                body={"epoch": epoch, "ttl_seconds": ttl_seconds},
            )
        if clean == "release":
            body = {"handoff_note": handoff_note}
            if epoch is not None:
                body["epoch"] = epoch
            return await hub.request("engine/leader/lease/release", method="POST", body=body)
        return {"ok": False, "error": f"unsupported action: {action}"}

    @mcp.tool(annotations=WRITE)
    async def v1_propose_team(
        task_id: str,
        kind: str,
        model: str,
        reviewer: str,
        reason: str,
        leader_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Call v1_get_subscriptions before choosing models. Propose a team for 15 minutes
        as an Owner-bound leader. No dispatch or quota override.
        kind: core_engine, bridge, integration, bugfix, regression_test, unit_test, repo_scan.
        Use canonical model IDs and a short public rationale. Never include credentials.
        """
        extra = {"X-Leader-Epoch": str(leader_epoch)} if leader_epoch is not None else None
        return await hub.request("engine/team/propose", method="POST", body={
            "task_id": task_id, "kind": kind, "model": model, "reviewer": reviewer, "reason": reason,
        }, extra_headers=extra)

    @mcp.tool(annotations=WRITE)
    async def v1_create_task(
        objective: str,
        context: str = "",
        acceptance_criteria: list[str] | None = None,
        repo_ref: str = "",
        base_sha: str = "",
        verify_cmd_id: str = "",
        lane: str = "L1_STANDARD",
        preapproved_reviewer_model: str = "",
        preapproved_reviewer_effort: str = "",
        max_auto_reworks: int | None = None,
        in_scope_paths: list[str] | None = None,
        out_of_scope_paths: list[str] | None = None,
        leader_epoch: int | None = None,
        idempotency_key: str | None = None,
        task_kind: str = "",
    ) -> dict[str, Any]:
        """Register a task as Leader. Reuse the same idempotency_key on uncertain retries.
        A creation_replayed result refers to the existing task, including subsequent edits.
        """
        body: dict[str, Any] = {
            "objective": objective,
            "task_kind": task_kind,
            "context": context if context.strip() else None,
            "repo_ref": repo_ref,
            "base_sha": base_sha,
            "verify_cmd_id": verify_cmd_id,
            "lane": lane,
            "preapproved_reviewer_model": preapproved_reviewer_model,
            "preapproved_reviewer_effort": preapproved_reviewer_effort,
        }
        if acceptance_criteria is not None:
            body["acceptance_criteria"] = acceptance_criteria
        if max_auto_reworks is not None:
            body["max_auto_reworks"] = max_auto_reworks
        if in_scope_paths is not None:
            body["in_scope_paths"] = in_scope_paths
        if out_of_scope_paths is not None:
            body["out_of_scope_paths"] = out_of_scope_paths
        extra = {"X-Leader-Epoch": str(leader_epoch)} if leader_epoch is not None else {}
        if idempotency_key is not None:
            extra["Idempotency-Key"] = idempotency_key
        return await hub.request("engine/tasks", method="POST", body=body, extra_headers=extra)

    @mcp.tool(annotations=READ)
    async def v1_await_pipeline(
        task_ids: list[str],
        timeout_s: float = 300.0,
        wait_all: bool = False,
    ) -> dict[str, Any]:
        """Suspend without polling until one (or all) tasks reach a settled pipeline state (QA_PASSED / PIPELINE_ESCALATED / VERIFIED / COMPLETED_READONLY / FAILED / RECONCILING)."""
        clean_ids = [t.strip() for t in task_ids if isinstance(t, str) and t.strip()]
        if not clean_ids:
            return {"ok": False, "error": "task_ids must be a non-empty list"}
        clamped_timeout = max(0.5, min(float(timeout_s), 600.0))
        qs = (
            f"task_ids={','.join(clean_ids)}"
            f"&timeout_s={clamped_timeout}"
            f"&wait_all={'true' if wait_all else 'false'}"
        )
        return await hub.request(
            f"engine/pipeline/await?{qs}",
            timeout=clamped_timeout + 15.0,
        )

    @mcp.tool(annotations=READ)
    async def v1_list_readonly_members() -> dict[str, Any]:
        """Leader: list Owner-enrolled MCP inspection sessions. Check v1_get_subscriptions too.
        Ready means a recent heartbeat and compatible profile, not a quota guarantee."""
        return await hub.request("engine/mcp/readonly-members")

    @mcp.tool(annotations=WRITE)
    async def v1_assign_readonly(
        task_id: str, revision: str, member_id: str, binding_id: str, model: str,
        idempotency_key: str, lease_seconds: float = 900.0, leader_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Leader: offer an L0_READONLY repo_scan to an explicitly enrolled MCP member.
        Use the task's updated_at as revision, the list's exact member/binding/model and a stable key.
        This queues an offer only. The member must pull and accept it. No wake, execution or QA."""
        headers = {"Idempotency-Key": idempotency_key}
        if leader_epoch is not None:
            headers["X-Leader-Epoch"] = str(leader_epoch)
        return await hub.request("engine/mcp/assignments", method="POST", extra_headers=headers, body={
            "task_id": task_id, "revision": revision, "member_id": member_id,
            "binding_id": binding_id, "model": model, "lease_seconds": lease_seconds,
        })

    @mcp.tool(annotations=READ)
    async def v1_my_assignments() -> dict[str, Any]:
        """Member: read this credential's outstanding repository inspections. This does not accept work.
        Never start when stop_required is true. Confirm stopped work with a CANCELLED report.
        Otherwise check scope and authorization before claiming with ACCEPTED. No writes or QA."""
        return await hub.request("engine/mcp/assignments")

    @mcp.tool(annotations=WRITE)
    async def v1_dispatch_task(
        task_id: str,
        model: str,
        idempotency_key: str,
        effort: str | None = None,
        workspace_path: str | None = None,
        lease_seconds: float = 300.0,
        session_id: str | None = None,
        conversation_id: str | None = None,
        client_entrypoint: str = "",
        leader_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Dispatch a V1 task attempt with an explicit Idempotency-Key (requires Owner-registered Leader MCP binding)."""
        body: dict[str, Any] = {
            "task_id": task_id,
            "model": model,
            "lease_seconds": lease_seconds,
            "client_entrypoint": client_entrypoint,
        }
        if effort is not None:
            body["effort"] = effort
        if workspace_path is not None:
            body["workspace_path"] = workspace_path
        if session_id is not None:
            body["session_id"] = session_id
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        extra = {"Idempotency-Key": idempotency_key}
        if leader_epoch is not None:
            extra["X-Leader-Epoch"] = str(leader_epoch)
        return await hub.request(
            "engine/dispatch",
            method="POST",
            body=body,
            extra_headers=extra,
            timeout=180.0,
        )

    @mcp.tool(annotations=WRITE)
    async def v1_qa_dispatch(
        task_id: str,
        idempotency_key: str,
        target_commit_sha: str | None = None,
        model: str = "gemini-hydrogen",
        effort: str | None = None,
        workspace_path: str | None = None,
        lease_seconds: float = 300.0,
        session_id: str | None = None,
        conversation_id: str | None = None,
        leader_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Dispatch an independent QA review attempt with an explicit Idempotency-Key (requires Owner-registered Leader MCP binding)."""
        body: dict[str, Any] = {
            "task_id": task_id,
            "model": model,
            "lease_seconds": lease_seconds,
        }
        if target_commit_sha is not None:
            body["target_commit_sha"] = target_commit_sha
        if effort is not None:
            body["effort"] = effort
        if workspace_path is not None:
            body["workspace_path"] = workspace_path
        if session_id is not None:
            body["session_id"] = session_id
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        extra = {"Idempotency-Key": idempotency_key}
        if leader_epoch is not None:
            extra["X-Leader-Epoch"] = str(leader_epoch)
        return await hub.request(
            "engine/qa/dispatch",
            method="POST",
            body=body,
            extra_headers=extra,
            timeout=180.0,
        )

    @mcp.tool(annotations=WRITE)
    async def v1_submit_report(
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        report_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
        evidence_ref: str | None = None,
    ) -> dict[str, Any]:
        """Report for the exact assigned attempt. Retry with the same report_id and payload.
        For MCP inspections use ACCEPTED before work, PROGRESS, then COMPLETED_READONLY with
        evidence_ref and payload.summary plus payload.checked_sha when base_sha is set.
        Use FAILED or CANCELLED only after stopping. SUBMITTED and QA_PASSED/QA_FAILED require
        their own separately authorized execution or QA session. Never include secrets or private reasoning."""
        body: dict[str, Any] = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "dispatch_id": dispatch_id,
            "report_id": report_id,
            "event_type": event_type,
            "payload": payload or {},
        }
        if commit_sha is not None:
            body["commit_sha"] = commit_sha
        if evidence_ref is not None:
            body["evidence_ref"] = evidence_ref
        return await hub.request("engine/mcp/reports", method="POST", body=body)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MeowAI V1 Scoped Cockpit MCP stdio server.")
    parser.add_argument("--client", required=True, choices=("antigravity", "chatgpt", "deepseek_harness"))
    parser.add_argument("--model", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--token-file", default=None, help="Optional local private file containing the bound MCP token")
    args = parser.parse_args()
    token = ""
    if args.token_file is not None:
        raw_path = args.token_file.strip()
        if not raw_path:
            parser.error("--token-file must be a non-empty file path")
        p = Path(raw_path)
        if not p.is_file():
            parser.error(f"Token file not found: {p}")
        token = p.read_text(encoding="utf-8").strip()
        if not token:
            parser.error(f"Token file is empty: {p}")
    else:
        token = os.environ.get("MEOW_COCKPIT_TOKEN", "").strip()
    if not token:
        parser.error("Set MEOW_COCKPIT_TOKEN or pass --token-file before starting meowteam.v1.mcp_v1")
    hub = CockpitHubClient(
        client_app=args.client,
        default_model=args.model,
        session_id=args.session_id,
        token=token,
        port=args.port,
    )

    def _keepalive_heartbeat() -> None:
        headers = {"Authorization": f"Bearer {hub.token}", "Origin": hub.origin}
        while True:
            try:
                with httpx.Client(base_url=hub.base_url, headers=headers, timeout=5.0, trust_env=False, follow_redirects=False) as client:
                    client.post("cockpit/mcp/heartbeat", json=hub.keepalive_body())
            except Exception:
                pass
            time.sleep(60.0)

    threading.Thread(target=_keepalive_heartbeat, name="meowai-mcp-heartbeat", daemon=True).start()
    build_v1_mcp(hub).run(transport="stdio")


if __name__ == "__main__":
    main()
