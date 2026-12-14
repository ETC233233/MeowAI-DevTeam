"""Explain shared capacity & quota pacing to a coordinator without granting dispatch permission."""
from datetime import datetime, timezone

POOLS = ("gemini", "antigravity_claude_gpt", "work_codex", "deepseek")


def pool_pacing(pool, reading, now=None):
    """Compute structured Quota Pacing metrics for P1-1 scheduling and brownout caps.

    Rules:
    - Hard floor: any fresh window < 10% -> `low_skip` (skip).
    - Use-it-or-lose-it: short window (<= 6h) resets within <= 60 min AND remaining >= 15%
      AND long window (if present) >= 20% -> `use_it_or_lose_it` (highest priority!).
    - Throttling / Brownout: long window `remaining_pct / remaining_window_pct < 1.0`
      OR non-expiring short window < 20% -> `throttling`, `brownout = True`.
    - DeepSeek wallet: balance <= 0 -> `low_skip`; > 0 -> `wallet_budget` (no brownout).
    """
    now = now or datetime.now(timezone.utc)
    metrics = reading.get("metrics", []) if isinstance(reading, dict) else []
    fresh = [m for m in metrics if not m.get("historical")]
    base = {
        "pool": pool,
        "pacing_tag": "unverified",
        "pace": None,
        "use_it_or_lose_it": False,
        "brownout": False,
        "hard_skip": False,
        "remaining_pct": None,
        "short_remaining_pct": None,
        "long_remaining_pct": None,
        "minutes_to_short_reset": None,
        "balance_cny": None,
    }
    if not fresh:
        return base

    if pool == "deepseek":
        bal = float(fresh[0].get("value") or 0.0)
        base["balance_cny"] = bal
        if bal <= 0:
            base["pacing_tag"] = "low_skip"
            base["hard_skip"] = True
        else:
            base["pacing_tag"] = "wallet_budget"
            base["pace"] = 1.0
        return base

    short_windows = [m for m in fresh if 0 < int(m.get("minutes") or 0) <= 360]
    long_windows = [m for m in fresh if int(m.get("minutes") or 0) >= 7 * 1440]
    low = min(fresh, key=lambda m: float(m.get("value") or 0.0))
    low_val = float(low.get("value") or 0.0)
    base["remaining_pct"] = low_val
    if short_windows:
        base["short_remaining_pct"] = float(short_windows[0].get("value") or 0.0)
    if long_windows:
        base["long_remaining_pct"] = float(long_windows[0].get("value") or 0.0)

    if low_val < 10.0:
        base["pacing_tag"] = "low_skip"
        base["hard_skip"] = True
        base["brownout"] = True
        return base

    if len(fresh) != len(metrics):
        return base

    # Compute long-window pace across ALL long windows BEFORE deciding use_it_or_lose_it
    pace_val = None
    throttling = False
    long_min_pct = None
    for m in long_windows:
        val = float(m.get("value") or 0.0)
        long_min_pct = val if long_min_pct is None else min(long_min_pct, val)
        if not m.get("reset"):
            return base
        try:
            reset_dt = datetime.fromisoformat(str(m["reset"]))
            if reset_dt.tzinfo is None:
                reset_dt = reset_dt.replace(tzinfo=timezone.utc)
            seconds_left = (reset_dt - now).total_seconds()
        except ValueError:
            return base
        period = float(m["minutes"]) * 60.0
        if not 0 < seconds_left <= period:
            return base
        rem_time_pct = 100.0 * seconds_left / period
        cur_pace = val / max(rem_time_pct, 0.01)
        pace_val = cur_pace if pace_val is None else min(pace_val, cur_pace)
        if val < rem_time_pct:
            throttling = True

    if long_min_pct is not None:
        base["long_remaining_pct"] = long_min_pct
    if pace_val is not None:
        base["pace"] = round(pace_val, 3)

    # Check short-window time-to-reset for use-it-or-lose-it (only when NO long window is low or throttling)
    short_mins_left = None
    if short_windows and short_windows[0].get("reset"):
        try:
            reset_dt = datetime.fromisoformat(str(short_windows[0]["reset"]))
            if reset_dt.tzinfo is None:
                reset_dt = reset_dt.replace(tzinfo=timezone.utc)
            short_mins_left = (reset_dt - now).total_seconds() / 60.0
            base["minutes_to_short_reset"] = round(short_mins_left, 1)
        except ValueError:
            short_mins_left = None

    long_ok = (long_min_pct is None or long_min_pct >= 20.0) and not throttling
    if (
        short_mins_left is not None
        and 0 < short_mins_left <= 60.0
        and (base["short_remaining_pct"] or 0.0) >= 15.0
        and long_ok
    ):
        base["use_it_or_lose_it"] = True
        base["pacing_tag"] = "use_it_or_lose_it"
        base["pace"] = round((base["short_remaining_pct"] or 0.0) / max(short_mins_left / 3.0, 1.0), 3)
        return base

    if low_val < 20.0:
        base["pacing_tag"] = "throttling"
        base["brownout"] = True
        return base
    if throttling or low_val < 30.0:
        base["pacing_tag"] = "throttling"
        base["brownout"] = throttling
        return base

    if not reading.get("plan"):
        return base
    base["pacing_tag"] = "healthy"
    return base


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
    pacing = pool_pacing(pool, reading, now)
    if pacing["use_it_or_lose_it"]:
        mins = pacing["minutes_to_short_reset"]
        rem = pacing["short_remaining_pct"]
        return "临期优先", f"5 小时窗口剩 {rem:.0f}% 且 {mins:.0f} 分钟后重置，优先消耗避免浪费"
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
        pacing = pool_pacing(pool, row, now)
        pools[pool] = {
            **source,
            "billing": "钱包" if pool == "deepseek" else "订阅",
            "usage": usage,
            "reason": reason,
            "pacing": pacing,
        }
    models = {}
    for p in registry.list_profiles():
        mid = p["model_id"]
        pool = "antigravity_claude_gpt" if p["pool"] == "claude" else p["pool"]
        if not pool and p["client_app"] == "chatgpt":
            pool = "work_codex"
        suggestion = pools.get(pool, {}).get("usage", "待核实")
        if p["status"] != "ACTIVE" or mid not in registry.active_route_models:
            suggestion = "未启用"
        elif suggestion == "日常候选" and p.get("tier") == "heavy_hitter":
            suggestion = "短时攻关"
        models[mid] = dict(
            pool=pool,
            role=p["role"],
            tier=p.get("tier", "daily_driver"),
            client=p["client_app"],
            usage=suggestion,
            effort=p["default_effort"],
            max_effort_ceiling=p.get("max_effort_ceiling", p["default_effort"]),
            task_types=p["allowed_task_types"],
            review=mid in registry.qa_route_models,
            owner_approval=p["pool"] == "claude",
            cua_enabled=bool(p.get("cua_enabled", False)),
        )
    return {"advisory_only": True, "pools": pools, "models": models}
