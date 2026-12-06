"""Read-only quota observations with strict collector allowlist and window/TTL validation.

Adapted from the unversioned P0 reference asset (E:/MeowAI-DevTeam/meowteam/quota_center.py)
and hardened for Issue #11 + PR #12 review (B1, B3):
- Collector source allowlist: only registered collector source IDs in
  TRUSTED_COLLECTOR_SOURCES[pool] are accepted; arbitrary/manual/fixture sources
  are marked `unverified` and fail closed.
- Required windows: percentage pools require ALL declared windows (e.g. both
  `five_hour_pct` and `weekly_pct`) to be present and valid; missing any required
  window fails closed (`status="unknown"`).
- Strict TTL / expires_at: if `ttl_seconds` or `expires_at` is explicitly provided
  but invalid (0, negative, string, bool, > MAX_AGE_SECONDS, malformed ISO, or
  non-positive window), fail closed (`status="invalid_ttl"`) with zero fallback.
- Account sharing is NEVER read or trusted from observation JSON.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
from tempfile import mkstemp

GROUPS = (
    ("gemini", "Gemini · 共享额度", "Antigravity", "Google AI Pro", "Gemini Neon、Gemini Hydrogen",
     "Antigravity / Models & Usage", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("antigravity_claude_gpt", "Claude 与 GPT · 共享额度", "Antigravity", "Google AI Pro",
     "Claude（按需逐单审批）、经 Owner 确认绑定关系的 Antigravity GPT",
     "Antigravity / Models & Usage", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("deepseek", "DeepSeek · 钱包", "DeepSeek API", "账户钱包", "DeepSeek V4.1 Flash",
     "DeepSeek 官方 GET /user/balance",
     (("balance_cny", "钱包余额 (CNY)", "CNY"), ("balance_usd", "钱包余额 (USD)", "USD"), ("today_cny", "今日已用", "CNY"))),
    ("work_codex", "Work / Codex · 账户用量", "OpenAI", "ChatGPT Plus", "Work、Codex（默认禁用）",
     "OpenAI 账户用量读取", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("dot", "Dot · 独立额度", "OpenAI", "未核实", "Dot（协调入口）",
     "未接入独立额度来源；不使用 Work / Codex 数字", ()),
)

MAX_AGE_SECONDS = 900

# Controlled collector source registry (allowlist per pool).
# Manual, fixture, self-reported, or arbitrary strings are rejected as unverified.
TRUSTED_COLLECTOR_SOURCES = {
    "gemini": frozenset({"collector:antigravity_usage"}),
    "antigravity_claude_gpt": frozenset({"collector:antigravity_usage"}),
    "deepseek": frozenset({"collector:deepseek_wallet"}),
    "work_codex": frozenset({"collector:openai_usage"}),
    "dot": frozenset(),
}

# Required metric fields per pool (all must be present and valid for status="snapshot").
REQUIRED_FIELDS = {
    "gemini": ("five_hour_pct", "weekly_pct"),
    "antigravity_claude_gpt": ("five_hour_pct", "weekly_pct"),
    "deepseek": ("balance_cny",),
    "work_codex": ("five_hour_pct", "weekly_pct"),
    "dot": (),
}


def _trusted_source(pool: str, raw) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned in TRUSTED_COLLECTOR_SOURCES.get(pool, frozenset()):
        return cleaned
    return None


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


def _parse_decimal_metric(value, unit: str) -> Decimal | None:
    """Parse a valid non-negative finite Decimal metric (accepts Decimal strings for currency)."""
    if isinstance(value, bool) or value is None:
        return None
    if unit == "%":
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
        dec = Decimal(str(value))
        return dec if Decimal("0") <= dec <= Decimal("100") else None
    # Monetary units: prefer exact string or int; allow finite float only for legacy numeric fixtures.
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dec = Decimal(text)
        except InvalidOperation:
            return None
    elif type(value) in (int, float) and math.isfinite(value):
        dec = Decimal(str(value))
    else:
        return None
    if not dec.is_finite() or not (Decimal("0") <= dec <= Decimal("1000000000")):
        return None
    return dec


def sign_observation(pool: str, row: dict, secret: bytes) -> str:
    """Compute canonical HMAC-SHA256 signature for one pool observation row."""
    if not isinstance(secret, (bytes, bytearray)) or not secret:
        raise ValueError("collector secret must be non-empty bytes")
    payload = {"pool": pool, **{k: v for k, v in row.items() if k != "signature"}}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hmac.new(bytes(secret), canonical, hashlib.sha256).hexdigest()


def _atomic_write_json(path: Path, data: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = mkstemp(prefix=".quota-obs-", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        tmp_path.replace(target)
    finally:
        tmp_path.unlink(missing_ok=True)


def write_signed_observations(path: Path, observations: dict, secret: bytes) -> None:
    """Trusted collector write helper: signs every pool row and writes atomically."""
    signed = {}
    for pool, row in observations.items():
        if isinstance(row, dict):
            signed[pool] = {**row, "signature": sign_observation(pool, row, secret)}
        else:
            signed[pool] = row
    _atomic_write_json(path, signed)


def update_signed_pool_observation(path: Path, pool: str, row: dict, secret: bytes) -> None:
    """Atomically sign and update a single pool entry without clobbering other pools."""
    target = Path(path)
    existing: dict = {}
    try:
        if target.exists():
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
    except (OSError, ValueError):
        existing = {}
    existing[pool] = {**row, "signature": sign_observation(pool, row, secret)}
    _atomic_write_json(target, existing)


def _verify_signature(pool: str, row: dict, secret: bytes | None) -> bool:
    if not secret:
        return False
    sig = row.get("signature")
    if not isinstance(sig, str) or len(sig) != 64:
        return False
    try:
        expected = sign_observation(pool, row, secret)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, sig)


def read_quota_center(
    path: Path,
    *,
    now: datetime | None = None,
    collector_secret: bytes | None = None,
) -> dict:
    """Read and validate quota observations from disk (strictly fail-closed).

    An observation is only trusted (`status="snapshot"`) when BOTH:
    1. `source` is in `TRUSTED_COLLECTOR_SOURCES[pool]`, AND
    2. `signature` verifies against `collector_secret` (HMAC-SHA256).
    Unsigned raw JSON—even with a registered collector source string—is rejected as `unverified`.
    """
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

        # Strict TTL validation: explicit but invalid ttl_seconds MUST reject (no fallback).
        ttl_invalid = False
        if "ttl_seconds" in row:
            ttl_raw = row.get("ttl_seconds")
            if (
                type(ttl_raw) not in (int, float)
                or not math.isfinite(ttl_raw)
                or not (0 < ttl_raw <= MAX_AGE_SECONDS)
            ):
                ttl_invalid = True
                ttl_seconds = None
            else:
                ttl_seconds = float(ttl_raw)
        else:
            ttl_seconds = float(MAX_AGE_SECONDS)

        # Strict expires_at validation: explicit but malformed expires_at MUST reject.
        expires_invalid = False
        expires_dt = None
        if "expires_at" in row:
            expires_dt = _parse_iso(row.get("expires_at"))
            if expires_dt is None:
                expires_invalid = True

        checked_dt = _parse_iso(row.get("checked_at"))
        checked_iso = None
        age = None
        if checked_dt is not None:
            delta = (now - checked_dt).total_seconds()
            if delta >= 0:
                checked_iso, age = checked_dt.isoformat(), delta

        if expires_dt is not None and checked_dt is not None and expires_dt <= checked_dt:
            expires_invalid = True

        trusted_src = _trusted_source(key, row.get("source"))
        sig_valid = _verify_signature(key, row, collector_secret)

        metrics = []
        valid_fields: dict[str, Decimal] = {}
        for field, label, unit in fields:
            dec_val = _parse_decimal_metric(row.get(field), unit) if checked_iso is not None else None
            if dec_val is not None:
                valid_fields[field] = dec_val
            metrics.append({
                "field": field,
                "label": label,
                "unit": unit,
                "value": format(dec_val, "f") if dec_val is not None else None,
            })

        if key == "deepseek":
            currency_raw = row.get("currency")
            currency = currency_raw.strip().upper() if isinstance(currency_raw, str) and currency_raw.strip() else "CNY"
            required = ("balance_usd",) if currency == "USD" else ("balance_cny",)
        else:
            currency = None
            required = REQUIRED_FIELDS.get(key, ())

        has_all_required = bool(required) and all(f in valid_fields for f in required)

        # Optional DeepSeek official API fields: is_available and account_binding
        is_available = row.get("is_available")
        if not isinstance(is_available, bool):
            is_available = None

        binding_raw = row.get("account_binding")
        if isinstance(binding_raw, dict):
            matched = binding_raw.get("matched") is True and binding_raw.get("connection_status") == "CONNECTED"
            connection_status = "CONNECTED" if matched else "NOT_CONNECTED"
            account_binding = {
                "api_account_id": binding_raw.get("api_account_id"),
                "agent_account_id": binding_raw.get("agent_account_id"),
                "matched": matched,
                "connection_status": connection_status,
            }
        else:
            account_binding = None
            connection_status = None

        if ttl_invalid or expires_invalid:
            status = "invalid_ttl"
        elif trusted_src is None or not sig_valid:
            status = "unverified" if (has_all_required or checked_iso is not None or row) else "unknown"
        elif (expires_dt is not None and now >= expires_dt) or (age is not None and ttl_seconds is not None and age > ttl_seconds):
            status = "historical"
        elif is_available is False:
            status = "exhausted"
        elif not has_all_required:
            status = "unknown"
        else:
            status = "snapshot"

        expires_iso = expires_dt.isoformat() if expires_dt is not None else None
        groups.append({
            "id": key,
            "title": title,
            "provider": provider,
            "plan": plan,
            "models": models,
            "source": trusted_src,
            "source_hint": default_source_hint,
            "checked_at": checked_iso if (has_all_required or is_available is False) else None,
            "expires_at": expires_iso if (has_all_required or is_available is False) else None,
            "ttl_seconds": ttl_seconds,
            "status": status,
            "currency": currency,
            "is_available": is_available,
            "account_binding": account_binding,
            "connection_status": connection_status,
            "metrics": metrics,
        })
    return {"groups": groups}
