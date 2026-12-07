"""Starlette routes mounting NeonBridgeAdapter onto the 8766 bridge server (S1-02)."""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..protocol import ShortText, StrictModel
from ..server import Problem, payload
from .neon_bridge import NeonBridgeAdapter


class BindSessionInput(StrictModel):
    conversation_id: str = Field(min_length=1, max_length=128)
    requested_model: str = Field(default="gemini-neon", min_length=1, max_length=64)
    requested_effort: str = Field(default="high", min_length=1, max_length=32)
    provider_account_ref: str = Field(default="google-ai-pro", min_length=1, max_length=128)
    ttl_seconds: float = Field(default=900.0, gt=0, le=86400)


class BridgeDispatchInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    attempt_id: str = Field(min_length=1, max_length=64)
    dispatch_id: str = Field(min_length=1, max_length=128)
    objective: ShortText
    workspace_ref: str = Field(default="", max_length=500)
    base_sha: str = Field(default="", max_length=64)
    model: str = Field(default="gemini-neon", min_length=1, max_length=64)
    effort: str = Field(default="high", min_length=1, max_length=32)
    session_id: str = Field(min_length=1, max_length=64)
    session_token: str = Field(min_length=16, max_length=256)
    report_url: str = Field(default="http://127.0.0.1:8766/api/v1/bridge/report", max_length=500)
    session_token_file: str = Field(default="", max_length=500)
    dispatch_mode: str = Field(default="dev", max_length=32)
    target_commit_sha: str = Field(default="", max_length=64)


class BridgeCancelInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    attempt_id: str = Field(min_length=1, max_length=64)
    dispatch_id: str = Field(min_length=1, max_length=128)
    reason: ShortText
    confirm: bool = False


class BridgeReportInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    attempt_id: str = Field(min_length=1, max_length=64)
    dispatch_id: str = Field(min_length=1, max_length=128)
    report_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=64)
    event_type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    commit_sha: str | None = Field(default=None, max_length=64)
    evidence_ref: str | None = Field(default=None, max_length=500)


def build_bridge_v1_routes(
    *,
    get_adapter: Callable[[Request], NeonBridgeAdapter],
    require_control_actor: Callable[[Request], str],
    require_bridge_mode: Callable[[], None],
    get_orchestrator: Callable[[Request], Any] | None = None,
) -> list[Route]:
    async def bind_session(request: Request):
        require_bridge_mode()
        role = require_control_actor(request)
        if role not in ("owner", "leader"):
            raise Problem(403, "仅 Owner 或 Leader 可绑定 8766 会话")
        body = await payload(request, BindSessionInput)
        adapter = get_adapter(request)
        res = await asyncio.to_thread(
            adapter.bind_session,
            conversation_id=body.conversation_id,
            requested_model=body.requested_model,
            requested_effort=body.requested_effort,
            provider_account_ref=body.provider_account_ref,
            ttl_seconds=body.ttl_seconds,
        )
        return JSONResponse(res, status_code=201)

    async def dispatch(request: Request):
        require_bridge_mode()
        role = require_control_actor(request)
        if role not in ("owner", "leader"):
            raise Problem(403, "仅 Owner 或 Leader 可向 8766 派单")
        body = await payload(request, BridgeDispatchInput)
        adapter = get_adapter(request)
        res = await asyncio.to_thread(
            adapter.dispatch,
            task_id=body.task_id,
            attempt_id=body.attempt_id,
            dispatch_id=body.dispatch_id,
            objective=body.objective,
            workspace_ref=body.workspace_ref,
            base_sha=body.base_sha,
            model=body.model,
            effort=body.effort,
            session_id=body.session_id,
            session_token=body.session_token,
            report_url=body.report_url,
            session_token_file=body.session_token_file,
            dispatch_mode=body.dispatch_mode,
            target_commit_sha=body.target_commit_sha,
        )
        code = 201 if res["status"] == "ACCEPTED" else 200
        return JSONResponse(res, status_code=code)

    async def status(request: Request):
        require_bridge_mode()
        role = require_control_actor(request)
        if role not in ("owner", "leader", "gemini-neon", "gemini-hydrogen"):
            raise Problem(403, "无权查询 8766 派单状态")
        dispatch_id = request.query_params.get("dispatch_id", "").strip()
        if not dispatch_id:
            raise Problem(422, "缺少 dispatch_id")
        task_id = request.query_params.get("task_id") or None
        attempt_id = request.query_params.get("attempt_id") or None
        adapter = get_adapter(request)
        res = await asyncio.to_thread(
            adapter.status,
            dispatch_id=dispatch_id,
            task_id=task_id,
            attempt_id=attempt_id,
        )
        return JSONResponse(res, status_code=200)

    async def cancel(request: Request):
        require_bridge_mode()
        role = require_control_actor(request)
        if role not in ("owner", "leader"):
            raise Problem(403, "仅 Owner 或 Leader 可取消派单")
        body = await payload(request, BridgeCancelInput)
        adapter = get_adapter(request)
        res = await asyncio.to_thread(
            adapter.cancel,
            actor=role,
            task_id=body.task_id,
            attempt_id=body.attempt_id,
            dispatch_id=body.dispatch_id,
            reason=body.reason,
            confirm=body.confirm,
        )
        return JSONResponse(res, status_code=200)

    async def report(request: Request):
        require_bridge_mode()
        session_token = request.headers.get("x-session-token", "").strip()
        if not session_token:
            raise Problem(401, "客户端回报必须携带短期 X-Session-Token")
        body = await payload(request, BridgeReportInput)
        adapter = get_adapter(request)
        res = await asyncio.to_thread(
            adapter.receive_report,
            task_id=body.task_id,
            attempt_id=body.attempt_id,
            dispatch_id=body.dispatch_id,
            report_id=body.report_id,
            session_id=body.session_id,
            session_token=session_token,
            event_type=body.event_type,
            payload=body.payload,
            commit_sha=body.commit_sha,
            evidence_ref=body.evidence_ref,
        )
        orchestrator = get_orchestrator(request) if get_orchestrator is not None else None
        if orchestrator is not None and res.get("status") == "RECORDED":
            ver = await asyncio.to_thread(
                orchestrator.auto_verify_on_submitted,
                task_id=body.task_id,
                attempt_id=body.attempt_id,
                report_result=res,
                event_type=body.event_type,
            )
            if ver is not None:
                res["verification"] = ver
        status_code = 202 if res.get("status") == "PENDING_VERIFICATION" else 200
        return JSONResponse(res, status_code=status_code)

    return [
        Route("/api/v1/bridge/sessions/bind", bind_session, methods=["POST"]),
        Route("/api/v1/bridge/dispatch", dispatch, methods=["POST"]),
        Route("/api/v1/bridge/status", status, methods=["GET"]),
        Route("/api/v1/bridge/cancel", cancel, methods=["POST"]),
        Route("/api/v1/bridge/report", report, methods=["POST"]),
    ]
