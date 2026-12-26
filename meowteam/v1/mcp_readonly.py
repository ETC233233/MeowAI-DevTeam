"""Opt-in, pull-only repository inspections. Assigning never starts a model or a shell."""
from __future__ import annotations

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..protocol import StrictModel
from ..server import Problem, payload
from .cockpit import COCKPIT_HEARTBEAT_TTL_SECONDS
from .engine import DispatchIntent, ReadonlyTarget


class Assignment(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    revision: str = Field(min_length=1, max_length=64)
    member_id: str = Field(min_length=1, max_length=600)
    binding_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=64)
    lease_seconds: float = Field(default=900, ge=30, le=3600, allow_inf_nan=False)


def members(app, engine):
    """Only Owner-enrolled members may receive a task. Never expose bearer credentials."""
    org = getattr(app.state, "org", None)
    if org is None:
        return []
    now = engine._now()
    bindings = {b["binding_id"]: b for b in app.state.cockpit.active_mcp_bindings(now=now)}
    tree = org.tree(active_mcp_ids=set(bindings), now=now, heartbeat_ttl=COCKPIT_HEARTBEAT_TTL_SECONDS)
    groups = list(tree["groups"])
    candidates = []
    while groups:
        group = groups.pop()
        groups.extend(group["children"])
        for m in group["members"]:
            if "mcp:readonly" not in m["permissions"] or m["role"].casefold() in ("owner", "leader"):
                continue
            binding = bindings.get(m["mcp_binding_id"])
            if not binding or (binding["client_app"], binding["model_id"], binding["session_id"]) != (
                    m["client_kind"], m["model"], m["session_id"]):
                continue
            profile = engine.profiles.get(m["model"])
            reason = ""
            if (not profile or profile.pool != "gemini" or profile.client_app != "antigravity"
                    or "repo_scan" not in profile.allowed_task_types):
                reason = "该模型未开放 MCP 仓库只读检查"
            elif profile.status != "ACTIVE" or profile.model_id not in engine.profiles.active_route_models:
                reason = "模型当前不可派发"
            elif m["status"] not in ("IDLE", "ONLINE"):
                reason = "等待成员空闲并上报有效心跳"
            candidates.append({
                "member_id": m["member_id"], "name": m["name"], "binding_id": binding["binding_id"],
                "model": m["model"], "client_app": binding["client_app"], "status": m["status"],
                "last_heartbeat_at": m["status_at"], "ready": not reason, "reason": reason,
            })
    return candidates


def enrolled(app, engine, member_id, binding_id):
    member = next((m for m in members(app, engine)
                   if m["member_id"] == member_id and m["binding_id"] == binding_id), None)
    if not member:
        raise Problem(403, "成员未获得 Owner 授予的 mcp:readonly 权限，或原会话绑定已变更")
    return member


def routes(engine, leader_auth, caller_id, binding_auth, idem_regex):
    async def available(r):
        leader_auth(r)
        return JSONResponse({"members": members(r.app, engine)}, headers={"Cache-Control": "no-store"})

    async def assign(r):
        _, sess, actor, binding, epoch = leader_auth(r)
        key = r.headers.get("idempotency-key", "")
        if not idem_regex.fullmatch(key):
            raise Problem(422, "只读派单必须提供有效的 Idempotency-Key")
        body = await payload(r, Assignment)
        caller = caller_id(sess, actor, binding)
        intent = DispatchIntent.from_request("mcp_readonly", actor, caller, body.model_dump())
        request = dict(dispatch_id=key, actor=actor, leader_binding_id=caller, leader_epoch=epoch)
        replay = engine.recover_dispatch(intent=intent, **request)
        if replay:
            return JSONResponse(replay)

        def target():
            member = enrolled(r.app, engine, body.member_id, body.binding_id)
            if member["model"] != body.model or body.binding_id == caller:
                raise Problem(403, "只读任务须交给所选模型的独立登记成员")
            if not member["ready"]:
                raise Problem(409, member["reason"])
            return ReadonlyTarget(body.member_id, body.binding_id, body.revision)

        target()
        await engine.refresh_for_dispatch(body.model)
        # Do not hold a lock during quota I/O. Re-read enrollment and heartbeat afterwards.
        with r.app.state.org._lock:
            if binding:
                leader_auth(r)
            result = engine.dispatch_attempt(
                **request, task_id=body.task_id, model=body.model, task_kind="repo_scan",
                lease_seconds=body.lease_seconds, readonly_target=target(), http_intent=intent,
            )
        return JSONResponse(result, status_code=201 if result["outcome"] == "ACCEPTED" else 200)

    async def mine(r):
        binding = binding_auth(r)
        items = engine.my_readonly_assignments(binding["binding_id"])
        for item in items:
            enrolled(r.app, engine, item["member_id"], binding["binding_id"])
        return JSONResponse({"assignments": items}, headers={"Cache-Control": "no-store"})

    return [
        Route("/api/v1/engine/mcp/readonly-members", available, methods=["GET"]),
        Route("/api/v1/engine/mcp/assignments", assign, methods=["POST"]),
        Route("/api/v1/engine/mcp/assignments", mine, methods=["GET"]),
    ]
