"""Starlette routes exposing the Live Model Cockpit and MCP bridge on 8770."""
from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any, Callable

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from ..protocol import LongText, ShortText, StrictModel
from ..server import Problem, integer, payload
from .cockpit import CockpitService


class CockpitSendInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    content: LongText
    conversation_id: str = Field(default="", max_length=128)
    allow_paused_override: bool = False


class CockpitNewSessionInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    prompt: LongText
    title: str = Field(default="", max_length=120)
    allow_paused_override: bool = False


class McpHeartbeatInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    client_app: str = Field(default="mcp", min_length=1, max_length=64)
    live_status: str = Field(default="IDLE", min_length=1, max_length=32)
    activity: str = Field(default="", max_length=240)
    active_conversation_id: str = Field(default="", max_length=128)
    observed_model: str | None = Field(default=None, max_length=128)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class McpPushMessageInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    client_app: str = Field(default="mcp", min_length=1, max_length=64)
    role: str = Field(default="assistant", min_length=1, max_length=32)
    content: LongText = ""
    thinking: str = Field(default="", max_length=6000)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    conversation_id: str = Field(default="", max_length=128)
    sender: str = Field(default="", max_length=64)


class McpPollInboxInput(StrictModel):
    model_id: str = Field(min_length=1, max_length=64)
    client_app: str = Field(default="mcp", min_length=1, max_length=64)
    limit: int = Field(default=10, ge=1, le=50)


def build_cockpit_routes(
    cockpit: CockpitService,
    *,
    resolve_auth: Callable[[Request], tuple[str, Any]],
    port: int = 8770,
    mcp_token: str | None = None,
) -> list[Route]:
    def require_mcp_bearer(r: Request) -> None:
        bearer, sess = resolve_auth(r)
        if sess is not None or not bearer:
            raise Problem(403, "MCP 客户端上报接口仅接受已认证的 Bearer 令牌")
        if mcp_token:
            _, _, supplied = bearer.partition(" ")
            if not secrets.compare_digest(supplied, mcp_token):
                raise Problem(403, "MCP 令牌无效")

    async def overview(r: Request):
        resolve_auth(r)
        data = await asyncio.to_thread(cockpit.list_overview)
        return JSONResponse(data)

    async def messages(r: Request):
        resolve_auth(r)
        model_id = (r.query_params.get("model_id") or "").strip()
        if not model_id:
            raise Problem(422, "缺少 model_id")
        conv_id = (r.query_params.get("conversation_id") or "").strip()
        limit = integer(r, "limit", 80, 1, 150)
        data = await asyncio.to_thread(cockpit.get_messages, model_id=model_id, conversation_id=conv_id, limit=limit)
        return JSONResponse(data)

    async def send(r: Request):
        resolve_auth(r)
        body = await payload(r, CockpitSendInput)
        res = await asyncio.to_thread(
            cockpit.send_message,
            model_id=body.model_id,
            content=body.content,
            conversation_id=body.conversation_id,
            allow_paused_override=body.allow_paused_override,
        )
        return JSONResponse(res, status_code=201)

    async def new_session(r: Request):
        resolve_auth(r)
        body = await payload(r, CockpitNewSessionInput)
        res = await asyncio.to_thread(
            cockpit.create_antigravity_session,
            model_id=body.model_id,
            prompt=body.prompt,
            title=body.title,
            allow_paused_override=body.allow_paused_override,
        )
        return JSONResponse(res, status_code=201)

    async def mcp_config(r: Request):
        resolve_auth(r)
        return JSONResponse(cockpit.build_mcp_configs(port=port))

    async def stream(r: Request):
        resolve_auth(r)

        async def event_gen():
            last_sig = ""
            # Send initial tick immediately so UI knows SSE connected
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
        require_mcp_bearer(r)
        body = await payload(r, McpHeartbeatInput)
        res = await asyncio.to_thread(
            cockpit.mcp_heartbeat,
            model_id=body.model_id,
            client_app=body.client_app,
            live_status=body.live_status,
            activity=body.activity,
            active_conversation_id=body.active_conversation_id,
            observed_model=body.observed_model,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
        )
        return JSONResponse(res, status_code=200)

    async def mcp_message(r: Request):
        require_mcp_bearer(r)
        body = await payload(r, McpPushMessageInput)
        res = await asyncio.to_thread(
            cockpit.mcp_push_message,
            model_id=body.model_id,
            client_app=body.client_app,
            role=body.role,
            content=body.content,
            thinking=body.thinking,
            tool_calls=body.tool_calls,
            conversation_id=body.conversation_id,
            sender=body.sender,
        )
        return JSONResponse(res, status_code=201)

    async def mcp_poll(r: Request):
        require_mcp_bearer(r)
        body = await payload(r, McpPollInboxInput)
        res = await asyncio.to_thread(
            cockpit.mcp_poll_inbox,
            model_id=body.model_id,
            client_app=body.client_app,
            limit=body.limit,
        )
        return JSONResponse(res, status_code=200)

    return [
        Route("/api/v1/cockpit/overview", overview, methods=["GET"]),
        Route("/api/v1/cockpit/messages", messages, methods=["GET"]),
        Route("/api/v1/cockpit/send", send, methods=["POST"]),
        Route("/api/v1/cockpit/sessions/new", new_session, methods=["POST"]),
        Route("/api/v1/cockpit/mcp-config", mcp_config, methods=["GET"]),
        Route("/api/v1/cockpit/stream", stream, methods=["GET"]),
        Route("/api/v1/cockpit/mcp/heartbeat", mcp_heartbeat, methods=["POST"]),
        Route("/api/v1/cockpit/mcp/message", mcp_message, methods=["POST"]),
        Route("/api/v1/cockpit/mcp/poll", mcp_poll, methods=["POST"]),
    ]
