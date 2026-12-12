"""Starlette routes exposing the hardened Live Model Cockpit and scoped MCP bridge on 8770."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from ..protocol import LongText, StrictModel
from ..server import Problem, integer, payload
from .cockpit import CockpitService


class CockpitSendInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    content: LongText
    conversation_id: str = Field(default="", max_length=128)
    session_id: str = Field(default="", max_length=128)
    source_model_id: str = Field(default="", max_length=64)
    source_conversation_id: str = Field(default="", max_length=128)
    sender: str = Field(default="", max_length=64)
    reply_to_message_id: str = Field(default="", max_length=128)


class CockpitReplyToSourceInput(StrictModel):
    reply_to_message_id: str = Field(min_length=4, max_length=128)
    content: LongText
    sender: str = Field(default="", max_length=64)


class CockpitNewSessionInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    prompt: LongText
    title: str = Field(default="", max_length=120)


class CockpitSelectSessionInput(StrictModel):
    conversation_id: str = Field(min_length=3, max_length=128)
    model_id: str = Field(min_length=1, max_length=64)
    title: str = Field(default="", max_length=120)
    show_progress_summary: bool = False


class CockpitProgressSummaryToggleInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    enabled: bool


class McpBindingCreateInput(StrictModel):
    client_app: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=3, max_length=128)
    ttl_seconds: float = Field(default=86400.0, gt=0, le=604800.0)


class McpHeartbeatInput(StrictModel):
    model_id: str | None = Field(default=None, max_length=64)
    client_app: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)
    live_status: str = Field(default="IDLE", min_length=1, max_length=32)
    activity: str = Field(default="", max_length=240)
    observed_model: str | None = Field(default=None, max_length=128)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class McpPushMessageInput(StrictModel):
    model_id: str | None = Field(default=None, max_length=64)
    client_app: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)
    role: str = Field(default="assistant", min_length=1, max_length=32)
    content: LongText = ""
    progress_summary: str = Field(default="", max_length=400)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    sender: str = Field(default="", max_length=64)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class McpPollInboxInput(StrictModel):
    model_id: str | None = Field(default=None, max_length=64)
    client_app: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)
    limit: int = Field(default=10, ge=1, le=50)
    lease_seconds: float = Field(default=30.0, ge=1.0, le=600.0)
    message_ids: list[str] | None = Field(default=None, max_length=50)


class McpAckInput(StrictModel):
    message_id: str = Field(min_length=4, max_length=128)
    lease_id: str = Field(min_length=4, max_length=128)
    model_id: str | None = Field(default=None, max_length=64)
    client_app: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)


class McpReplyToSourceInput(StrictModel):
    reply_to_message_id: str = Field(min_length=4, max_length=128)
    content: LongText
    sender: str = Field(default="", max_length=64)
    model_id: str | None = Field(default=None, max_length=64)
    client_app: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=128)


def build_cockpit_routes(
    cockpit: CockpitService,
    *,
    resolve_auth: Callable[[Request], tuple[str, Any]],
    owner_only: Callable[[str, Any], None],
    port: int = 8770,
    on_mcp_heartbeat: Callable[[dict[str, Any], str, float], None] | None = None,
) -> list[Route]:
    def verify_owner_token(bearer: str) -> None:
        _, _, supplied = bearer.partition(" ")
        if not mcp_token or not secrets.compare_digest(supplied, mcp_token):
            raise Problem(403, "需要已配置的 Owner 令牌")

    def require_owner_or_session(r: Request) -> tuple[str, Any]:
        bearer, sess = resolve_auth(r)
        if sess is None:
            verify_owner_token(bearer)
        return bearer, sess

    def require_binding_owner(r: Request) -> None:
        bearer, sess = resolve_auth(r)
        owner_only(bearer, sess)

    def resolve_scoped_mcp_binding(r: Request) -> dict[str, Any]:
        bearer, sess = resolve_auth(r)
        if sess is not None or not bearer:
            raise Problem(403, "MCP 接口仅接受客户端+会话绑定的独立 Bearer 凭据")
        _, _, supplied = bearer.partition(" ")
        return cockpit.verify_mcp_binding(supplied)

    async def overview(r: Request):
        require_owner_or_session(r)
        data = await asyncio.to_thread(cockpit.list_overview)
        return JSONResponse(data)

    async def messages(r: Request):
        require_owner_or_session(r)
        model_id = (r.query_params.get("model_id") or "").strip()
        if not model_id:
            raise Problem(422, "缺少 model_id")
        conv_id = (r.query_params.get("conversation_id") or "").strip()
        limit = integer(r, "limit", 80, 1, 150)
        data = await asyncio.to_thread(cockpit.get_messages, model_id=model_id, conversation_id=conv_id, limit=limit)
        return JSONResponse(data)

    async def send(r: Request):
        require_owner_or_session(r)
        body = await payload(r, CockpitSendInput)
        res = await asyncio.to_thread(
            cockpit.send_message,
            model_id=body.model_id,
            content=body.content,
            conversation_id=body.conversation_id,
            session_id=body.session_id,
            source_model_id=body.source_model_id,
            source_conversation_id=body.source_conversation_id,
            sender=body.sender,
            reply_to_message_id=body.reply_to_message_id,
        )
        return JSONResponse(res, status_code=201)

    async def reply_to_source(r: Request):
        require_owner_or_session(r)
        body = await payload(r, CockpitReplyToSourceInput)
        res = await asyncio.to_thread(
            cockpit.reply_to_source,
            reply_to_message_id=body.reply_to_message_id,
            content=body.content,
            sender=body.sender,
        )
        return JSONResponse(res, status_code=201)

    async def new_session(r: Request):
        require_owner_or_session(r)
        body = await payload(r, CockpitNewSessionInput)
        res = await asyncio.to_thread(
            cockpit.create_antigravity_session,
            model_id=body.model_id,
            prompt=body.prompt,
            title=body.title,
        )
        return JSONResponse(res, status_code=201)

    async def select_session(r: Request):
        _, sess = require_owner_or_session(r)
        body = await payload(r, CockpitSelectSessionInput)
        actor = sess.role if sess is not None else "owner"
        res = await asyncio.to_thread(
            cockpit.select_session,
            conversation_id=body.conversation_id,
            model_id=body.model_id,
            title=body.title,
            actor=actor,
            show_progress_summary=body.show_progress_summary,
        )
        return JSONResponse(res, status_code=201)

    async def toggle_progress_summary(r: Request):
        _, sess = require_owner_or_session(r)
        cid = r.path_params["conversation_id"]
        body = await payload(r, CockpitProgressSummaryToggleInput)
        actor = sess.role if sess is not None else "owner"
        res = await asyncio.to_thread(
            cockpit.set_session_progress_summary,
            conversation_id=cid,
            model_id=body.model_id,
            enabled=body.enabled,
            actor=actor,
        )
        return JSONResponse(res, status_code=200)

    async def unselect_session(r: Request):
        require_owner_or_session(r)
        cid = r.path_params["conversation_id"]
        res = await asyncio.to_thread(cockpit.unselect_session, conversation_id=cid)
        return JSONResponse(res, status_code=200)

    async def mcp_bindings(r: Request):
        if r.method == "GET":
            require_owner_or_session(r)
            return JSONResponse({"bindings": await asyncio.to_thread(cockpit.list_mcp_bindings)})
        require_binding_owner(r)
        body = await payload(r, McpBindingCreateInput)
        res = await asyncio.to_thread(
            cockpit.issue_mcp_binding,
            client_app=body.client_app,
            model_id=body.model_id,
            session_id=body.session_id,
            ttl_seconds=body.ttl_seconds,
        )
        return JSONResponse(res, status_code=201)

    async def revoke_mcp_binding(r: Request):
        require_binding_owner(r)
        binding_id = r.path_params["binding_id"]
        res = await asyncio.to_thread(cockpit.revoke_mcp_binding, binding_id)
        return JSONResponse(res)

    async def mcp_config(r: Request):
        require_owner_or_session(r)
        return JSONResponse(cockpit.build_mcp_configs(port=port))

    async def stream(r: Request):
        require_owner_or_session(r)

        async def event_gen():
            last_sig = ""
            for _ in range(180):
                if await r.is_disconnected():
                    break
                sig = await asyncio.to_thread(cockpit.state_signature)
                if sig != last_sig:
                    last_sig = sig
                    yield f"event: update\ndata: {json.dumps({'sig': sig})}\n\n"
                else:
                    yield ": keepalive\n\n"
                await asyncio.sleep(1.5)

        return StreamingResponse(event_gen(), media_type="text/event-stream")

    async def mcp_heartbeat(r: Request):
        binding = resolve_scoped_mcp_binding(r)
        body = await payload(r, McpHeartbeatInput)
        observed_at = time.time()
        res = await asyncio.to_thread(
            cockpit.mcp_heartbeat,
            binding=binding,
            live_status=body.live_status,
            activity=body.activity,
            observed_model=body.observed_model,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
            client_app=body.client_app,
            model_id=body.model_id,
            session_id=body.session_id,
        )
        if on_mcp_heartbeat is not None:
            await asyncio.to_thread(on_mcp_heartbeat, binding, body.live_status, observed_at)
        return JSONResponse(res, status_code=200)

    async def mcp_poll(r: Request):
        binding = resolve_scoped_mcp_binding(r)
        body = await payload(r, McpPollInboxInput)
        res = await asyncio.to_thread(
            cockpit.mcp_poll_inbox,
            binding=binding,
            limit=body.limit,
            lease_seconds=body.lease_seconds,
            message_ids=body.message_ids,
            client_app=body.client_app,
            model_id=body.model_id,
            session_id=body.session_id,
        )
        return JSONResponse(res, status_code=200)

    async def mcp_ack(r: Request):
        binding = resolve_scoped_mcp_binding(r)
        body = await payload(r, McpAckInput)
        res = await asyncio.to_thread(
            cockpit.mcp_ack_message,
            binding=binding,
            message_id=body.message_id,
            lease_id=body.lease_id,
            client_app=body.client_app,
            model_id=body.model_id,
            session_id=body.session_id,
        )
        return JSONResponse(res, status_code=200)

    async def mcp_message(r: Request):
        binding = resolve_scoped_mcp_binding(r)
        body = await payload(r, McpPushMessageInput)
        res = await asyncio.to_thread(
            cockpit.mcp_push_message,
            binding=binding,
            role=body.role,
            content=body.content,
            progress_summary=body.progress_summary,
            tool_calls=body.tool_calls,
            sender=body.sender,
            client_app=body.client_app,
            model_id=body.model_id,
            session_id=body.session_id,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
        )
        return JSONResponse(res, status_code=201)

    async def mcp_reply_to_source(r: Request):
        binding = resolve_scoped_mcp_binding(r)
        body = await payload(r, McpReplyToSourceInput)
        res = await asyncio.to_thread(
            cockpit.reply_to_source,
            reply_to_message_id=body.reply_to_message_id,
            content=body.content,
            binding=binding,
            sender=body.sender,
            client_app=body.client_app,
            model_id=body.model_id,
            session_id=body.session_id,
        )
        return JSONResponse(res, status_code=201)

    return [
        Route("/api/v1/cockpit/overview", overview, methods=["GET"]),
        Route("/api/v1/cockpit/messages", messages, methods=["GET"]),
        Route("/api/v1/cockpit/send", send, methods=["POST"]),
        Route("/api/v1/cockpit/reply-to-source", reply_to_source, methods=["POST"]),
        Route("/api/v1/cockpit/sessions/new", new_session, methods=["POST"]),
        Route("/api/v1/cockpit/sessions/select", select_session, methods=["POST"]),
        Route("/api/v1/cockpit/sessions/{conversation_id}/progress-summary", toggle_progress_summary, methods=["POST"]),
        Route("/api/v1/cockpit/sessions/{conversation_id}", unselect_session, methods=["DELETE"]),
        Route("/api/v1/cockpit/mcp/bindings", mcp_bindings, methods=["GET", "POST"]),
        Route("/api/v1/cockpit/mcp/bindings/{binding_id}", revoke_mcp_binding, methods=["DELETE"]),
        Route("/api/v1/cockpit/mcp-config", mcp_config, methods=["GET"]),
        Route("/api/v1/cockpit/stream", stream, methods=["GET"]),
        Route("/api/v1/cockpit/mcp/heartbeat", mcp_heartbeat, methods=["POST"]),
        Route("/api/v1/cockpit/mcp/poll", mcp_poll, methods=["POST"]),
        Route("/api/v1/cockpit/mcp/ack", mcp_ack, methods=["POST"]),
        Route("/api/v1/cockpit/mcp/message", mcp_message, methods=["POST"]),
        Route("/api/v1/cockpit/mcp/reply-to-source", mcp_reply_to_source, methods=["POST"]),
    ]
