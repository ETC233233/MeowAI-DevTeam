"""Team suggestions never issue permits, reserve slots or invoke model clients."""
from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..protocol import StrictModel
from ..server import Problem, payload
from ..subscriptions import pool_pacing
from .profiles import resolve_stage_effort

NEON = "https://deepmind.google/models/model-cards/gemini-4-neon/"
HYDROGEN = "https://deepmind.google/models/model-cards/gemini-4-hydrogen/"
DEEPSEEK_DOCS = "https://api-docs.deepseek.com/updates/"
# Same published evaluation series (Terminal-Bench 4.1, Nov-Dec 2026).
BENCH = {
    "gemini-neon": (65.2, NEON),
    "gemini-hydrogen": (57.0, HYDROGEN),
    "gpt-6.2-sol": (61.5, NEON),
    "deepseek-v4.1-flash-1017": (61.1, DEEPSEEK_DOCS),
    "claude-opus-5.5": (65.8, NEON),
    "claude-sonnet-5.5": (63.9, HYDROGEN),
}
KINDS = ("core_engine", "bridge", "integration", "bugfix", "regression_test", "unit_test", "repo_scan")


# Adjustable priorities, not probabilities. Agent / Vals / terminal scores, Dec 2026.
LEADER_EVAL = {
    "gemini-neon": (75.8, 69.23, 65.2),
    "claude-opus-5.5": (71.6, 68.70, 65.8),
    "gpt-6.2-sol": (73.0, 65.07, 61.5),
    "gemini-hydrogen": (71.6, 67.07, 57.0),
    "claude-sonnet-5.5": (60.4, 69.45, 63.9),
}
Weight = Annotated[int, Field(strict=True, ge=0, le=100)]


class Priorities(StrictModel):
    leader: Weight
    execute: Weight
    qa: Weight


def defaults(mid):
    scores = LEADER_EVAL.get(mid)
    # Neutral starting priority for missing evidence. QA has no direct benchmark.
    lead = round(sum(x*w for x, w in zip(scores, (.5, .3, .2)))) if scores else 50
    return Priorities(leader=lead, execute=round(BENCH[mid][0]) if mid in BENCH else 50, qa=50)


class PlanInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    mode: Literal["manual", "ability", "smart", "leader", "weighted"] = "ability"
    tactical_mode: Literal["eco", "balanced", "sprint"] = "balanced"
    weights: dict[str, Priorities] = Field(default_factory=dict, max_length=32)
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


_EVIDENCE_ALIASES = {
    "deepseek": "deepseek-v4.1-flash-1017",
    "deepseek-flash": "deepseek-v4.1-flash-1017",
    "deepseek-1214": "deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1214": "deepseek-v4.1-flash-1017",
}


def evidence(mid):
    key = _EVIDENCE_ALIASES.get(str(mid or "").strip().lower(), mid)
    if key in BENCH:
        score, url = BENCH[key]
        return dict(version="4.1", score=score, url=url)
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
    lease = engine.get_leader_lease()
    if int(lease.get("epoch") or 0) > 0:
        if not lease.get("active"):
            return None
        prop_epoch = proposal.get("leader_epoch")
        if prop_epoch is None or int(prop_epoch) != int(lease["epoch"]):
            return None
        if lease.get("holder_binding_id") and proposal.get("binding") != lease["holder_binding_id"]:
            return None
    bindings = app.state.cockpit.active_mcp_bindings(now=engine._now(), binding_id=proposal["binding"])
    if not any(leader_member(app, b) for b in bindings):
        return None
    return proposal


def validate_weights(engine, req):
    if set(req.weights) - {p["model_id"] for p in engine.profiles.list_profiles()}:
        raise Problem(422, "权重包含未知成员")


def bound_leaders(app, engine):
    return {b["model_id"] for b in app.state.cockpit.active_mcp_bindings(now=engine._now())
            if leader_member(app, b)}


def weighted_plan(rows, qa, leaders, original, *, pacing_by_pool=None, pools=None, verified=False):
    pacing_by_pool = pacing_by_pool or {}
    pools = pools or {}
    by_id = {c["id"]: c for c in rows}
    queues = {}
    for role in ("leader", "execute", "qa"):
        queue = []
        for c in rows:
            mid = c["id"]
            weight = c["weights"][role]
            reasons = list(c["capacity"])
            if weight == 0:
                reasons.append("权重为零")
            if role == "leader":
                if mid not in leaders:
                    reasons.append("未绑定 Leader")
                if not c["active"]:
                    reasons.append("未启用")
            elif role == "execute":
                reasons.extend(c["blockers"])
            elif mid not in qa:
                reasons.append("无复核权限")
            elif mid == original:
                reasons.append("不能自审")
            queue.append(dict(id=mid, weight=weight, skip=list(dict.fromkeys(reasons))))
        queues[role] = sorted(queue, key=lambda row: -row["weight"])

    def ready(role):
        return [r["id"] for r in queues[role] if not r["skip"]]

    def _pair_budget_ok(exec_id: str, rev_id: str) -> bool:
        if verified:
            return True
        ec = by_id.get(exec_id)
        rc = by_id.get(rev_id)
        if not ec or not rc or ec["pool_key"] != rc["pool_key"]:
            return True
        in_flight = int(pools.get(ec["pool"], {}).get("in_use_slots", 0) or 0)
        return not _whole_task_same_pool_unsafe(pacing_by_pool.get(ec["pool_key"]), in_flight_slots=in_flight)

    reviewers = ready("qa")
    for item in queues["execute"]:
        if not item["skip"]:
            if not any(q != item["id"] for q in reviewers):
                item["skip"].append("缺少可用独立复核者")
            elif not any(q != item["id"] and _pair_budget_ok(item["id"], q) for q in reviewers):
                item["skip"].append("同池整单预算低于 10% 底线且无可用跨池复核者")
    executor = original or next(iter(ready("execute")), "")
    reviewer = ""
    if executor:
        for item in queues["qa"]:
            if item["id"] == executor and not item["skip"]:
                item["skip"].append("不能自审")
            elif not item["skip"] and not _pair_budget_ok(executor, item["id"]):
                item["skip"].append("同池整单预算低于 10% 底线")
        reviewer = next((q for q in ready("qa") if q != executor), "")
    return dict(queues=queues, leader=next(iter(ready("leader")), ""), model=executor, reviewer=reviewer)


def _normalize_pool_key(profile_dict: dict) -> str:
    pool = str(profile_dict.get("pool") or "")
    if pool == "claude":
        return "antigravity_claude_gpt"
    if not pool and profile_dict.get("client_app") == "chatgpt":
        return "work_codex"
    return pool


def _pacing_rank(pacing: dict | None) -> tuple[int, float]:
    if not pacing:
        return (1, 0.0)
    if pacing.get("hard_skip"):
        return (-10, 0.0)
    if pacing.get("use_it_or_lose_it"):
        return (4, float(pacing.get("pace") or 10.0))
    tag = pacing.get("pacing_tag")
    if tag == "healthy":
        return (3, float(pacing.get("pace") or 1.0))
    if tag == "wallet_budget":
        return (2, 1.0)
    if tag == "throttling":
        return (1, float(pacing.get("pace") or 0.5))
    return (1, 0.0)


def _whole_task_same_pool_unsafe(
    pool_pacing_info: dict | None,
    *,
    est_builder_pct: float = 5.0,
    est_reviewer_pct: float = 3.0,
    in_flight_slots: int = 0,
    floor_pct: float = 10.0,
) -> bool:
    if not pool_pacing_info:
        return False
    rem = pool_pacing_info.get("remaining_pct")
    if rem is None:
        return False
    in_flight_reserve = max(0, int(in_flight_slots)) * 2.0
    return (float(rem) - float(est_builder_pct) - float(est_reviewer_pct) - in_flight_reserve) < float(floor_pct)


def plan(engine, task, req, proposal=None, leaders=(), readings=None, now=None):
    validate_weights(engine, req)
    if req.kind not in KINDS:
        raise Problem(422, "不支持的任务类型")
    pools = {s["pool_id"]: s for s in engine.list_pool_states()}
    if readings is None and getattr(engine, "direct_reader", None) is not None:
        try:
            readings = engine.direct_reader.readings()
        except Exception:
            readings = None
    pacing_by_pool = {}
    if isinstance(readings, dict):
        for pkey, rdata in readings.items():
            pacing_by_pool[pkey] = pool_pacing(pkey, rdata, now=now)

    history = {} if req.mode == "weighted" else local_history(engine, task)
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
        pkey = _normalize_pool_key(profile)
        pacing = pacing_by_pool.get(pkey)
        reasons = []
        try:
            registry.resolve_for_dispatch(mid)
        except ValueError:
            reasons.append("未开放执行" if profile["status"] != "PAUSED" else "已暂停")
        if req.kind not in profile["allowed_task_types"]:
            reasons.append("未配置此任务类型")
        supports_task = not reasons
        capacity = []
        if not profile["pool"]:
            capacity.append("未绑定额度池")
        elif pacing and pacing.get("hard_skip"):
            capacity.append("额度不足 10%，硬跳过")
        elif availability != "AVAILABLE" or pool.get("expired"):
            capacity.append("额度未就绪")
        elif pool.get("effective_max_slots", 0) <= pool.get("in_use_slots", 0):
            capacity.append("并发已满")
        reasons.extend(capacity)
        wins, total = history.get(mid, (0, 0))
        candidates.append(dict(
            id=mid,
            name=profile["display_name"],
            pool=profile["pool"],
            pool_key=pkey,
            tier=profile.get("tier", "daily_driver"),
            default_effort=profile.get("default_effort", "medium"),
            max_effort_ceiling=profile.get("max_effort_ceiling", profile.get("default_effort", "medium")),
            weights=req.weights.get(mid, defaults(mid)).model_dump(),
            capacity=capacity,
            active=profile["status"] == "ACTIVE",
            quota=availability,
            pacing=pacing,
            supports_task=supports_task,
            blockers=reasons,
            benchmark=evidence(mid),
            passed=wins,
            samples=total,
        ))
    by_id = {c["id"]: c for c in candidates}
    verified = task.get("verified_attempt_id")
    requested = req.model
    reviewer = req.reviewer
    reason = ""
    blockers = []
    budget_note = ""
    if task.get("dispatch_frozen") or task.get("active_attempt_id") or task["status"] not in ("OPEN", "VERIFIED"):
        blockers.append("任务状态不允许派发")
    if req.mode == "leader":
        if not proposal or proposal["kind"] != req.kind:
            blockers.append("等待已绑定的 Leader 为此任务类型提交建议")
            requested = reviewer = ""
        else:
            requested, reviewer, reason = proposal["model"], proposal["reviewer"], proposal["reason"]

    def _pick_best_reviewer(executor_id: str, explicit_reviewer: str = "") -> tuple[str, str, list[str]]:
        exec_cand = by_id.get(executor_id)
        exec_pool = exec_cand["pool_key"] if exec_cand else ""
        exec_raw_pool = exec_cand["pool"] if exec_cand else ""
        exec_in_flight = int(pools.get(exec_raw_pool, {}).get("in_use_slots", 0) or 0)
        same_pool_unsafe = (not verified) and _whole_task_same_pool_unsafe(
            pacing_by_pool.get(exec_pool),
            in_flight_slots=exec_in_flight,
        )

        if explicit_reviewer:
            rev_blockers: list[str] = []
            r_cand = by_id.get(explicit_reviewer)
            if r_cand is not None:
                if r_cand["capacity"]:
                    rev_blockers.append(f"复核者 {explicit_reviewer} 不可用：{'、'.join(r_cand['capacity'])}")
                if exec_pool and r_cand["pool_key"] == exec_pool and same_pool_unsafe:
                    rev_blockers.append("整单预算不足：同池执行与复核合并预计低于 10% 底线，请更换跨池复核者")
            return explicit_reviewer, "", rev_blockers

        qa_cands = [by_id[q] for q in qa if q != executor_id and q in by_id]
        if not qa_cands:
            return "", "", ["缺少独立复核者，不能自审"]
        ready_qa = [c for c in qa_cands if not c["capacity"] and c["tier"] != "owner_approval"]
        feasible_qa = [
            c for c in ready_qa
            if not (exec_pool and c["pool_key"] == exec_pool and same_pool_unsafe)
        ]

        def _qa_rank(c):
            cross_pool = 1 if (exec_pool and c["pool_key"] != exec_pool) else 0
            budget_safe = 0 if (not cross_pool and same_pool_unsafe) else 1
            p_rank = _pacing_rank(c["pacing"])
            score = BENCH.get(c["id"], (-1,))[0]
            return (budget_safe, cross_pool, p_rank, score)

        if feasible_qa:
            best = max(feasible_qa, key=_qa_rank)
            note = ""
            if exec_pool and best["pool_key"] != exec_pool and same_pool_unsafe:
                note = f"同池整单预算将跌破 10%，已自动切换跨池复核者 {best['id']}"
            elif exec_pool and best["pool_key"] != exec_pool:
                note = f"已优先匹配跨池独立复核者 {best['id']}"
            return best["id"], note, []

        pool_set = ready_qa or [c for c in qa_cands if c["tier"] != "owner_approval"] or qa_cands
        preview_best = max(pool_set, key=_qa_rank)
        if same_pool_unsafe and ready_qa:
            return (
                preview_best["id"],
                "",
                ["整单预算不足：同池执行与复核合并预计低于 10% 底线，且暂无可用跨池复核者"],
            )
        return (
            preview_best["id"],
            "",
            ["缺少可用独立复核者（复核池额度未就绪或低于 10% 硬底线）"],
        )

    if verified:
        requested = engine.get_attempt(verified)["model_id"]
        reason = "执行者取自已验证提交"
    elif req.mode in ("ability", "smart"):
        compatible = [
            c for c in candidates
            if c["supports_task"]
            and c["tier"] != "owner_approval"
            and any(q != c["id"] and (not reviewer or reviewer == q) for q in qa)
        ]
        ready_execs = [c for c in compatible if not c["blockers"]]
        feasible_pairs = [c for c in ready_execs if not _pick_best_reviewer(c["id"], reviewer)[2]]
        eligible = feasible_pairs or ready_execs or compatible
        # Do not compare local percentages when only one candidate has enough observations.
        use_local = bool(eligible) and all(c["samples"] >= 5 for c in eligible)
        is_hard_task = req.kind in ("core_engine", "bridge") or str(task.get("lane") or "").upper() == "L2_HIGH_RISK"

        def _tier_bonus(c):
            t = c["tier"]
            if req.tactical_mode == "eco":
                return 2 if t in ("daily_driver", "fast_helper") else 0
            if req.tactical_mode == "sprint":
                return 2 if t == "heavy_hitter" else (1 if t == "daily_driver" else 0)
            # balanced: daily_driver for normal tasks, heavy_hitter allowed/favored for hard tasks
            if is_hard_task:
                return 2 if t in ("heavy_hitter", "daily_driver") else 0
            return 2 if t == "daily_driver" else (1 if t == "fast_helper" else 0)

        def rank(c):
            score = BENCH.get(c["id"], (-1,))[0]
            if req.mode == "smart" or pacing_by_pool:
                return (
                    _pacing_rank(c["pacing"]),
                    _tier_bonus(c),
                    c["passed"] / c["samples"] if use_local else 0,
                    score,
                )
            return (c["passed"] / c["samples"] if use_local else 0, score)

        chosen = max(eligible, key=rank, default=None)
        requested = chosen["id"] if chosen else ""
        if req.mode == "smart" or pacing_by_pool:
            p_info = chosen.get("pacing") if chosen else None
            if p_info and p_info.get("use_it_or_lose_it"):
                reason = "临期窗口优先消耗 + 角色档位与能力匹配"
            else:
                reason = "按额度燃速比、角色档位与独立复核资格筛选，并参考 Terminal-Bench 4.1"
        else:
            reason = ("同仓库验证通过率优先，同分参考 Terminal-Bench 4.1" if use_local else
                      "按任务类型、可用额度与独立复核资格筛选，再参考 Terminal-Bench 4.1")
        if chosen and chosen["blockers"]:
            reason = "仅预选，等待额度或空闲名额。 " + reason
    review = engine.review_constraints(task)
    returned = review["executor"] if not verified else None
    if verified and review["rejected"]:
        blockers.append("独立复核未通过，请由 Owner 退回原执行者修改")
    roster = {}
    if req.mode == "weighted":
        roster = weighted_plan(
            candidates,
            qa,
            leaders,
            requested if verified else returned or "",
            pacing_by_pool=pacing_by_pool,
            pools=pools,
            verified=bool(verified),
        )
        unavailable = returned and not any(
            row["id"] == returned and not row["skip"] for row in roster["queues"]["execute"]
        )
        if blockers or unavailable:
            roster.update(model="", reviewer="", leader="")
        requested, reviewer = roster["model"], roster["reviewer"]
        reason = "保留已验证执行者，按权重选择复核者" if verified else "按岗位权重顺次递补"
        if not reviewer:
            blockers.append("暂无可用独立复核者")
    if returned:
        if requested != returned:
            blockers.append("退回任务须由原执行者修改")
        else:
            reason = "退回原执行者，须提交新的候选 SHA"
    if not requested or requested not in by_id:
        blockers.append("当前无可用执行方案")
    elif not verified:
        blockers.extend(by_id[requested]["blockers"])
    if requested and (reviewer or req.mode != "weighted"):
        picked_reviewer, budget_note, reviewer_blockers = _pick_best_reviewer(requested, reviewer)
        reviewer = picked_reviewer
        if reviewer not in qa or reviewer == requested:
            blockers.append("缺少独立复核者，不能自审")
        elif verified:
            r = by_id[reviewer]
            blockers.extend(x for x in r["blockers"] if x != "未配置此任务类型")
        else:
            for rb in reviewer_blockers:
                if rb not in blockers:
                    blockers.append(rb)
            if budget_note and not reviewer_blockers:
                reason = f"{reason}；{budget_note}" if reason else budget_note

    # Stage-based recommended efforts (P1-2) respecting model ceiling & brownout cap
    lane = str(task.get("lane") or "L1_STANDARD")
    dev_prof = registry.get(requested) if requested else None
    qa_prof = registry.get(reviewer) if reviewer else None
    dev_brownout = bool((by_id.get(requested, {}).get("pacing") or {}).get("brownout"))
    qa_brownout = bool((by_id.get(reviewer, {}).get("pacing") or {}).get("brownout"))
    rec_dev_effort = (
        resolve_stage_effort(dev_prof, stage="scan" if req.kind == "repo_scan" else "dev", lane=lane, brownout=dev_brownout)
        if dev_prof else ""
    )
    rec_qa_effort = (
        resolve_stage_effort(qa_prof, stage="qa", lane=lane, brownout=qa_brownout)
        if qa_prof else ""
    )

    return dict(
        roster=roster,
        task_id=task["task_id"],
        mode=req.mode,
        tactical_mode=req.tactical_mode,
        kind=req.kind,
        model=requested,
        reviewer=reviewer,
        recommended_dev_effort=rec_dev_effort,
        recommended_qa_effort=rec_qa_effort,
        budget_note=budget_note,
        reason=reason or ("等待提名" if req.mode == "leader" else "手动指定"),
        candidates=candidates,
        blockers=list(dict.fromkeys(blockers)),
        revision=task["updated_at"],
        stage="qa" if verified else "execute",
        sha=task.get("verified_commit_sha"),
    )


def _is_codex_target(engine, result) -> bool:
    target = result["reviewer" if result["stage"] == "qa" else "model"]
    profile = engine.profiles.get(target)
    return bool(profile and profile.pool in ("work_codex", "deepseek"))


def runtime_blocks(engine, task, orchestrator, result, adapter=None, codex_adapter=None, desktop_fusion=None):
    blocks = []
    target = result["reviewer" if result["stage"] == "qa" else "model"]
    profile = engine.profiles.get(target)
    if profile and profile.pool == "work_codex":
        if not codex_adapter:
            blocks.append("尚未接入 Codex 执行器")
        repo_ref = str(task.get("repo_ref") or "").strip()
        workspace_path = str(task.get("workspace_path") or "").strip()
        if repo_ref:
            mapped = bool(orchestrator and orchestrator.resolve_repo_path(repo_ref))
            is_abs_dir = False
            try:
                from pathlib import Path
                p = Path(repo_ref)
                is_abs_dir = p.is_absolute() and p.is_dir()
            except OSError:
                is_abs_dir = False
            if not mapped and not is_abs_dir and not workspace_path:
                blocks.append("此仓库未映射到本机工作区，请填写本机目录路径")
        elif not workspace_path:
            blocks.append("请填写目标项目目录（或仓库映射名）后再派发给 Codex")
        return blocks

    if not task["base_sha"] or not task["verify_cmd_id"] or not task["repo_ref"]:
        blocks.append("请配置仓库、基准提交和验证命令")
    elif not orchestrator or not orchestrator.resolve_repo_path(task["repo_ref"]):
        blocks.append("此仓库未映射到本机工作区")
    if profile and profile.pool == "deepseek":
        ds_desktop_online = bool(desktop_fusion is not None and desktop_fusion.is_online("deepseek_harness"))
        if ds_desktop_online:
            # Native desktop fusion uses the running desktop client's own account & sidebar;
            # only keep hard cash-pool budget gate / route-enabled checks!
            if adapter is not None:
                for code in adapter.wake_blockers():
                    if code in ("ROUTE_DISABLED", "BUDGET_GATE_REQUIRED"):
                        blocks.append({"ROUTE_DISABLED": "DeepSeek 自动派单未启用",
                                       "BUDGET_GATE_REQUIRED": "钱包预算门禁未接入"}.get(code, code))
            return blocks
        if not adapter:
            blocks.append("尚未接入 DeepSeek 执行器")
        else:
            for code in adapter.wake_blockers():
                blocks.append({"ROUTE_DISABLED": "DeepSeek 自动派单未启用",
                               "CLIENT_MISSING": "未找到 DeepSeek Harness",
                               "BUDGET_GATE_REQUIRED": "钱包预算门禁未接入",
                               "ACCOUNT_UNVERIFIED": "执行账户未与查询钱包核验",
                               "EXECUTION_ADMISSION_REQUIRED": "受控执行器未接入"}.get(code, code))
        return blocks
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
    if choice.task_id != body.task_id:
        raise Problem(422, "需要匹配的任务与目标会话")
    task = engine.get_task(body.task_id)
    proposal = get_proposal(request.app, engine, task) if choice.mode == "leader" else None
    result = plan(engine, task, choice, proposal)
    if not _is_codex_target(engine, result) and not (body.conversation_id or "").strip():
        raise Problem(422, "需要匹配的任务与目标会话")
    if (result["stage"] != stage or result["revision"] != choice.revision
            or result["model"] != choice.selected_model or result["reviewer"] != choice.selected_reviewer
            or body.model != result["model" if stage == "execute" else "reviewer"]
            or (stage == "qa" and (not result["sha"] or body.target_commit_sha != result["sha"]))):
        raise Problem(409, "任务或人选发生变化，请重新预览")
    blocks = result["blockers"] + runtime_blocks(
        engine,
        task,
        orchestrator,
        result,
        getattr(request.app.state, "deepseek_adapter", None),
        getattr(request.app.state, "codex_adapter", None),
        getattr(request.app.state, "desktop_fusion", None),
    )
    if blocks:
        raise Problem(409, "；".join(blocks))


def routes(engine, control, resolve, orchestrator):
    async def preview(r):
        control(r)
        req = await payload(r, PlanInput)
        task = engine.get_task(req.task_id)
        proposal = get_proposal(r.app, engine, task) if req.mode == "leader" else None
        result = plan(engine, task, req, proposal, bound_leaders(r.app, engine) if req.mode == "weighted" else ())
        result["runtime"] = runtime_blocks(
            engine,
            task,
            orchestrator,
            result,
            getattr(r.app.state, "deepseek_adapter", None),
            getattr(r.app.state, "codex_adapter", None),
            getattr(r.app.state, "desktop_fusion", None),
        )
        result["needs_conversation"] = not _is_codex_target(engine, result)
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
        validate_weights(engine, req)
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
        raw_epoch = (r.headers.get("x-leader-epoch") or "").strip()
        claimed_epoch = None
        if raw_epoch:
            if not raw_epoch.isdigit():
                raise Problem(422, "X-Leader-Epoch 必须为非负整数")
            claimed_epoch = int(raw_epoch)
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
        event, cur_epoch = engine.record_team_proposal(
            task_id=body.task_id,
            binding_id=binding["binding_id"],
            claimed_epoch=claimed_epoch,
            proposal_data=data,
        )
        return JSONResponse({"event_id": event, "leader_epoch": cur_epoch, "executed": False}, status_code=201)

    return [Route("/api/v1/engine/team/" + action, handler, methods=["POST"])
            for action, handler in (("preview", preview), ("save", save), ("propose", propose))]
