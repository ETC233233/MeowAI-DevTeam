"""Explain shared capacity to a coordinator without granting dispatch permission."""
from datetime import datetime, timezone

POOLS = ("gemini", "antigravity_claude_gpt", "work_codex", "deepseek")


def usage_hint(pool, reading, now):
    metrics = reading.get("metrics", [])
    fresh = [m for m in metrics if not m["historical"]]
    if not fresh:
        return "待核实", "没有当前读数"
    if pool == "deepseek":
        if fresh[0]["value"] <= 0:
            return "暂缓", "钱包余额不足"
        return "按预算", "按量计费，先检查任务预算与授权"
    low = min(fresh, key=lambda m: m["value"])
    if low["value"] < 10:
        return "暂缓", f"{low['label']}剩余不足 10%，等待刷新"
    if len(fresh) != len(metrics):
        return "待核实", "部分窗口已过期"
    if low["value"] < 30:
        return "短时攻关", f"{low['label']}剩余不足 30%，限关键任务"
    long_windows = [m for m in fresh if m["minutes"] >= 7 * 1440]
    if not long_windows:
        return "待核实", "缺少长期窗口，无法判断持续用量"
    for m in long_windows:
        if not m["reset"]:
            return "待核实", "长期窗口重置时间未知"
        seconds_left = (datetime.fromisoformat(m["reset"]) - now).total_seconds()
        period = m["minutes"] * 60
        if not 0 < seconds_left <= period:
            return "待核实", "重置时间与周期不符"
        if m["value"] < 100 * seconds_left / period:
            return "短时攻关", f"{m['label']}剩余额度占比低于剩余时间占比"
    if not reading.get("plan"):
        return "待核实", "套餐未识别，暂不推荐长期运行"
    return "日常候选", "当前额度和长期窗口余量符合均匀使用进度"


def subscription_advice(readings, registry, now=None):
    now = now or datetime.now(timezone.utc)
    pools = {}
    for pool in POOLS:
        row = readings.get(pool, {})
        source = {"plan": row.get("plan"), "plan_source": row.get("plan_source", row.get("source")) if row.get("plan") else None}
        usage, reason = usage_hint(pool, row, now)
        pools[pool] = {**source, "billing": "钱包" if pool == "deepseek" else "订阅",
                       "usage": usage, "reason": reason}
    models = {}
    for p in registry.list_profiles():
        mid = p["model_id"]
        pool = "antigravity_claude_gpt" if p["pool"] == "claude" else p["pool"]
        if not pool and p["client_app"] == "chatgpt":
            pool = "work_codex"
        suggestion = pools.get(pool, {}).get("usage", "待核实")
        if p["status"] != "ACTIVE" or mid not in registry.active_route_models:
            suggestion = "未启用"
        elif suggestion == "日常候选" and p["role"] in ("chief_escalation", "chief_fallback"):
            suggestion = "短时攻关"
        models[mid] = dict(pool=pool, role=p["role"], client=p["client_app"], usage=suggestion,
                           effort=p["default_effort"], task_types=p["allowed_task_types"],
                           review=mid in registry.qa_route_models, owner_approval=p["pool"] == "claude")
    return {"advisory_only": True, "pools": pools, "models": models}
