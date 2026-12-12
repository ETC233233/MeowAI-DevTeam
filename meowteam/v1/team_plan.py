"""Team suggestions never issue permits, reserve slots or invoke model clients."""
from __future__ import annotations

import json
from typing import Literal

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..protocol import StrictModel
from ..server import Problem, payload

NEON = "https://deepmind.google/models/model-cards/gemini-4-neon/"
HYDROGEN = "https://deepmind.google/models/model-cards/gemini-4-hydrogen/"
# Same published evaluation series, November 2026. Only 4.1 is used for ranking.
BENCH = {
    "gemini-neon": (65.2, NEON),
    "gemini-hydrogen": (57.0, HYDROGEN),
    "gpt-6.2-sol": (61.5, NEON),
    "claude-opus-5.5": (65.8, NEON),
    "claude-sonnet-5.5": (63.9, HYDROGEN),
}
KINDS = ("core_engine", "bridge", "integration", "bugfix", "regression_test", "unit_test", "repo_scan")


class PlanInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    mode: Literal["manual", "ability", "leader"] = "ability"
    kind: str = Field(default="bugfix", max_length=40)
    model: str = Field(default="", max_length=64)
    reviewer: str = Field(default="", max_length=64)


class Selection(PlanInput):
    revision: str = Field(min_length=1, max_length=64)
    selected_model: str = Field(min_length=1, max_length=64)
    selected_reviewer: str = Field(min_length=1, max_length=64)


class Proposal(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    kind: str = Field(max_length=40)
    model: str = Field(min_length=1, max_length=64)
    reviewer: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=300)


def evidence(mid):
    if mid in BENCH:
        score, url = BENCH[mid]
        return dict(version="4.1", score=score, url=url)
    if mid == "deepseek-v4.1-flash-1017":
        return dict(version="4.0", score=42.3, url="https://api-docs.deepseek.com/updates/")
    return None


def local_history(engine, task):
    # Count only concluded deterministic verifications, not timeouts or bridge failures.
    with engine._lock:
        rows = engine._conn.execute("""
            SELECT a.model_id, a.status FROM attempts a JOIN tasks t ON t.task_id=a.task_id
            WHERE t.repo_ref=? AND a.status IN ('VERIFIED','FAILED')
              AND a.commit_sha IS NOT NULL AND a.evidence_ref IS NOT NULL
              AND EXISTS (SELECT 1 FROM events e WHERE e.attempt_id=a.attempt_id
                          AND e.event_type IN ('verification.passed','verification.failed'))
            ORDER BY a.updated_at DESC LIMIT 200
        """, (task["repo_ref"],)).fetchall() if task["repo_ref"] else []
    counts = {}
    for row in rows:
        stats = counts.setdefault(row["model_id"], [0, 0])
        stats[0] += int(row["status"] == "VERIFIED")
        stats[1] += 1
    return counts


def latest(engine, task_id, event):
    with engine._lock:
        row = engine._conn.execute(
            "SELECT payload_summary FROM events WHERE task_id=? AND event_type=? ORDER BY seq DESC LIMIT 1",
            (task_id, event)).fetchone()
    return json.loads(row[0]) if row else None


def record(engine, task_id, event, source, data):
    with engine._tx() as conn:
        return engine._append_event(conn, task_id=task_id, event_type=event, source=source, payload_summary=data)


def leader_member(app, binding):
    org = app.state.org
    if org is None:
        return False
    tree = org.tree(active_mcp_ids={binding["binding_id"]})
    groups = list(tree["groups"])
    while groups:
        group = groups.pop()
        groups.extend(group["children"])
        for m in group["members"]:
            if (m["mcp_binding_id"] == binding["binding_id"] and m["role"].casefold() == "leader"
                    and m["model"] == binding["model_id"] and m["client_kind"] == binding["client_app"]
                    and m["session_id"] == binding["session_id"]):
                return True
    return False


def get_proposal(app, engine, task):
    proposal = latest(engine, task["task_id"], "team.proposed")
    if not proposal or proposal["expires"] <= engine._now() or proposal["revision"] != task["updated_at"]:
        return None
    bindings = app.state.cockpit.active_mcp_bindings(now=engine._now(), binding_id=proposal["binding"])
    if not any(leader_member(app, b) for b in bindings):
        return None
    return proposal


def plan(engine, task, req, proposal=None):
    if req.kind not in KINDS:
        raise Problem(422, "不支持的任务类型")
    pools = {s["pool_id"]: s for s in engine.list_pool_states()}
    history = local_history(engine, task)
    registry = engine.profiles
    qa = []
    for mid in registry.qa_route_models:
        try:
            registry.resolve_for_qa_dispatch(mid)
            qa.append(mid)
        except ValueError:
            continue
    candidates = []
    for profile in registry.list_profiles():
        mid = profile["model_id"]
        pool = pools.get(profile["pool"], {})
        availability = pool.get("effective_availability", "UNKNOWN")
        reasons = []
        try:
            registry.resolve_for_dispatch(mid)
        except ValueError:
            reasons.append("未开放执行" if profile["status"] != "PAUSED" else "已暂停")
        if req.kind not in profile["allowed_task_types"]:
            reasons.append("未配置此任务类型")
        supports_task = not reasons
        if availability != "AVAILABLE" or pool.get("expired"):
            reasons.append("额度未就绪")
        elif pool.get("effective_max_slots", 0) <= pool.get("in_use_slots", 0):
            reasons.append("并发已满")
        wins, total = history.get(mid, (0, 0))
        candidates.append(dict(id=mid, name=profile["display_name"], pool=profile["pool"],
                               quota=availability, supports_task=supports_task, blockers=reasons, benchmark=evidence(mid),
                               passed=wins, samples=total))
    by_id = {c["id"]: c for c in candidates}
    verified = task.get("verified_attempt_id")
    requested = req.model
    reviewer = req.reviewer
    reason = ""
    blockers = []
    if task.get("dispatch_frozen") or task.get("active_attempt_id") or task["status"] not in ("OPEN", "VERIFIED"):
        blockers.append("任务状态不允许派发")
    if req.mode == "leader":
        if not proposal or proposal["kind"] != req.kind:
            blockers.append("等待已绑定的 Leader 为此任务类型提交建议")
            requested = reviewer = ""
        else:
            requested, reviewer, reason = proposal["model"], proposal["reviewer"], proposal["reason"]
    if verified:
        requested = engine.get_attempt(verified)["model_id"]
        reason = "执行者取自已验证提交"
    elif req.mode == "ability":
        compatible = [c for c in candidates if c["supports_task"] and any(
            q != c["id"] and (not reviewer or reviewer == q) for q in qa)]
        eligible = [c for c in compatible if not c["blockers"]] or compatible
        # Do not compare local percentages when only one candidate has enough observations.
        use_local = bool(eligible) and all(c["samples"] >= 5 for c in eligible)
        def rank(c):
            score = BENCH.get(c["id"], (-1,))[0]
            return (c["passed"] / c["samples"] if use_local else 0, score)
        chosen = max(eligible, key=rank, default=None)
        requested = chosen["id"] if chosen else ""
        reason = ("同仓库验证通过率优先，同分参考 Terminal-Bench 4.1" if use_local else
                  "按任务类型、可用额度与独立复核资格筛选，再参考 Terminal-Bench 4.1")
        if chosen and chosen["blockers"]:
            reason = "仅预选，等待额度或空闲名额。 " + reason
    if not requested or requested not in by_id:
        blockers.append("当前无可用执行方案")
    elif not verified:
        blockers.extend(by_id[requested]["blockers"])
    if requested:
        reviewer = reviewer or next((q for q in qa if q != requested), "")
        if reviewer not in qa or reviewer == requested:
            blockers.append("缺少独立复核者，不能自审")
        elif verified:
            r = by_id[reviewer]
            blockers.extend(x for x in r["blockers"] if x != "未配置此任务类型")
    return dict(task_id=task["task_id"], mode=req.mode, kind=req.kind, model=requested,
                reviewer=reviewer, reason=reason or ("等待提名" if req.mode == "leader" else "手动指定"), candidates=candidates,
                blockers=list(dict.fromkeys(blockers)), revision=task["updated_at"],
                stage="qa" if verified else "execute", sha=task.get("verified_commit_sha"))


def runtime_blocks(engine, task, orchestrator, result):
    blocks = []
    if not task["base_sha"] or not task["verify_cmd_id"] or not task["repo_ref"]:
        blocks.append("请配置仓库、基准提交和验证命令")
    elif not orchestrator or not orchestrator.resolve_repo_path(task["repo_ref"]):
        blocks.append("此仓库未映射到本机工作区")
    if not orchestrator or not orchestrator.bridge_url or not orchestrator.bridge_leader_token:
        blocks.append("尚未接通执行桥")
    # The built-in HTTP sender rejects unbounded execution in neon_bridge.
    if orchestrator and orchestrator.bridge_url and orchestrator.transport is None and (
            result["reviewer" if result["stage"] == "qa" else "model"] or "").startswith("gemini-"):
        blocks.append("当前真实执行桥缺少受控授权和额度上限，已停止发送")
    return blocks


def check_selection(request, engine, orchestrator, body, stage):
    choice = body.selection
    if not choice:
        return
    if choice.task_id != body.task_id or not (body.conversation_id or "").strip():
        raise Problem(422, "需要匹配的任务与目标会话")
    task = engine.get_task(body.task_id)
    proposal = get_proposal(request.app, engine, task) if choice.mode == "leader" else None
    result = plan(engine, task, choice, proposal)
    if (result["stage"] != stage or result["revision"] != choice.revision
            or result["model"] != choice.selected_model or result["reviewer"] != choice.selected_reviewer
            or body.model != result["model" if stage == "execute" else "reviewer"]
            or (stage == "qa" and (not result["sha"] or body.target_commit_sha != result["sha"]))):
        raise Problem(409, "任务或人选发生变化，请重新预览")
    blocks = result["blockers"] + runtime_blocks(engine, task, orchestrator, result)
    if blocks:
        raise Problem(409, "；".join(blocks))


def routes(engine, control, resolve, orchestrator):
    async def preview(r):
        control(r)
        req = await payload(r, PlanInput)
        task = engine.get_task(req.task_id)
        proposal = get_proposal(r.app, engine, task) if req.mode == "leader" else None
        result = plan(engine, task, req, proposal)
        result["runtime"] = runtime_blocks(engine, task, orchestrator, result)
        result["saved"] = latest(engine, task["task_id"], "team.saved")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    async def save(r):
        _, session = control(r)
        req = await payload(r, PlanInput)
        task = engine.get_task(req.task_id)
        if req.kind not in KINDS or (req.model and not engine.profiles.get(req.model)):
            raise Problem(422, "未知任务类型或成员")
        if req.reviewer and req.reviewer not in engine.profiles.qa_route_models:
            raise Problem(422, "未知复核者")
        data = req.model_dump()
        if req.mode != "manual":
            data["model"] = ""
        if req.mode == "leader":
            data["reviewer"] = ""
        record(engine, task["task_id"], "team.saved", session.role if session else "owner", data)
        return JSONResponse(data)

    async def propose(r):
        bearer, session = resolve(r)
        if session is not None or not bearer:
            raise Problem(403, "需要已绑定的 Leader MCP 会话")
        binding = r.app.state.cockpit.verify_mcp_binding(bearer.partition(" ")[2])
        if not leader_member(r.app, binding):
            raise Problem(403, "仅 Owner 绑定的 Leader 能提出建议")
        body = await payload(r, Proposal)
        task = engine.get_task(body.task_id)
        if not body.reason.strip() or body.kind not in KINDS or body.model == body.reviewer:
            raise Problem(422, "请提供任务类型、理由及不同的执行和复核成员")
        try:
            prof, _ = engine.profiles.resolve_for_dispatch(body.model)
            engine.profiles.resolve_for_qa_dispatch(body.reviewer, executor_model_id=prof.model_id)
        except ValueError as exc:
            raise Problem(422, str(exc)) from exc
        if body.kind not in prof.allowed_task_types:
            raise Problem(422, "模型不支持该任务类型")
        data = dict(body.model_dump(), revision=task["updated_at"], binding=binding["binding_id"],
                    expires=engine._now()+900)
        event = record(engine, body.task_id, "team.proposed", "leader", data)
        return JSONResponse({"event_id": event, "executed": False}, status_code=201)

    return [Route("/api/v1/engine/team/" + action, handler, methods=["POST"])
            for action, handler in (("preview", preview), ("save", save), ("propose", propose))]
