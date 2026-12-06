"""Read-only quota observations with source & freshness verification.

Adapted from the unversioned P0 reference asset (E:/MeowAI-DevTeam/meowteam/quota_center.py)
and tightened for Issue #11:
- Every pool observation must carry a verifiable non-empty `source`, valid `checked_at`
  (timezone-aware ISO-8601), and remain within its TTL (`expires_at` or `MAX_AGE_SECONDS`).
- Missing, malformed, or unverified observations fail closed (`status="unknown"` or
  `status="unverified"`).
- Shared account membership (such as GPT sharing `antigravity_claude_gpt`) is only recognized
  when explicit `account_evidence` with `verified=True` is present in the observation.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

GROUPS = (
    ("gemini", "Gemini · 共享额度", "Antigravity", "Google AI Pro", "Gemini Neon、Gemini Hydrogen",
     "Antigravity / Models & Usage", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("antigravity_claude_gpt", "Claude 与 GPT · 共享额度", "Antigravity", "Google AI Pro",
     "Claude（按需逐单审批）、经账号证据确认的 Antigravity GPT",
     "Antigravity / Models & Usage", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("deepseek", "DeepSeek · 钱包", "DeepSeek Harness", "账户钱包", "DeepSeek V4.1 Flash",
     "Harness 客户端余额面板", (("balance_cny", "钱包余额", "CNY"), ("today_cny", "今日已用", "CNY"))),
    ("work_codex", "Work / Codex · 账户用量", "OpenAI", "ChatGPT Plus", "Work、Codex（默认禁用）",
     "OpenAI 账户用量读取", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("dot", "Dot · 独立额度", "OpenAI", "未核实", "Dot（协调入口）",
     "未接入独立额度来源；不使用 Work / Codex 数字", ()),
)

MAX_AGE_SECONDS = 900

FORBIDDEN_SOURCES = frozenset({
    "",
    "unknown",
    "unverified",
    "self_reported",
    "manual_unverified",
    "inferred",
    "mock",
})


def _valid_source(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in FORBIDDEN_SOURCES:
        return None
    return cleaned


def _parse_iso(raw) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        stamp = datetime.fromisoformat(raw.strip())
    except (TypeError, ValueError, OverflowError):
        return None
    if stamp.tzinfo is None:
        return None
    return stamp


def _parse_account_evidence(raw) -> dict:
    if not isinstance(raw, dict):
        return {"verified": False, "account_id": None, "members": []}
    verified = raw.get("verified") is True
    account_id = raw.get("account_id")
    account_id = account_id.strip() if isinstance(account_id, str) and account_id.strip() else None
    members_raw = raw.get("members")
    members = (
        [m.strip() for m in members_raw if isinstance(m, str) and m.strip()]
        if isinstance(members_raw, list)
        else []
    )
    if not verified or not account_id:
        return {"verified": False, "account_id": account_id, "members": []}
    return {"verified": True, "account_id": account_id, "members": members}


def read_quota_center(path: Path, *, now: datetime | None = None) -> dict:
    """Read and validate quota observations from disk (strictly fail-closed)."""
    now = datetime.now(timezone.utc) if now is None else now
    try:
        with Path(path).open("rb") as fd:
            data = json.loads(fd.read(65536))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}

    groups = []
    for key, title, provider, plan, models, default_source_hint, fields in GROUPS:
        row = data.get(key)
        row = row if isinstance(row, dict) else {}

        observed_source = _valid_source(row.get("source"))
        checked_dt = _parse_iso(row.get("checked_at"))
        expires_dt = _parse_iso(row.get("expires_at"))
        ttl_raw = row.get("ttl_seconds")
        ttl_seconds = (
            float(ttl_raw)
            if type(ttl_raw) in (int, float) and 0 < ttl_raw <= MAX_AGE_SECONDS
            else float(MAX_AGE_SECONDS)
        )

        checked_iso = None
        age = None
        if checked_dt is not None:
            delta = (now - checked_dt).total_seconds()
            if delta >= 0:
                checked_iso, age = checked_dt.isoformat(), delta

        metrics = []
        for field, label, unit in fields:
            value = row.get(field)
            valid = type(value) in (int, float) and 0 <= value <= (100 if unit == "%" else 1_000_000_000)
            metrics.append({
                "label": label,
                "unit": unit,
                "value": value if (checked_iso is not None and valid) else None,
            })

        has_observation = any(m["value"] is not None for m in metrics)
        if not has_observation:
            status = "unknown"
        elif observed_source is None:
            status = "unverified"
        elif (expires_dt is not None and now >= expires_dt) or (age is not None and age > ttl_seconds):
            status = "historical"
        else:
            status = "snapshot"

        expires_iso = expires_dt.isoformat() if expires_dt is not None else None
        groups.append({
            "id": key,
            "title": title,
            "provider": provider,
            "plan": plan,
            "models": models,
            "source": observed_source,
            "source_hint": default_source_hint,
            "checked_at": checked_iso if has_observation else None,
            "expires_at": expires_iso if has_observation else None,
            "ttl_seconds": ttl_seconds,
            "status": status,
            "metrics": metrics,
            "account_evidence": _parse_account_evidence(row.get("account_evidence")),
        })
    return {"groups": groups}
