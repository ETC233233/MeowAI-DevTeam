"""Real trusted Gemini shared-pool quota collector and signed snapshot validator (M2).

Contract:
- Collector source ID: `collector:antigravity_usage` (allowlisted in `quota_center.TRUSTED_COLLECTOR_SOURCES['gemini']`).
- Verifies local Antigravity installation identity (`installation_id`) and binds explicit subscription-pool
  identity (`pool_id='gemini'`, `provider='google_ai_pro'`, `client_app='antigravity'`, `account_ref`)
  inside the HMAC-SHA256 signed snapshot payload so snapshots cannot be replayed across pools or forged.
- Preserves the snapshot's original `checked_at` and `expires_at` strictly; re-importing never extends TTL.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Any

from ..quota_center import (
    MAX_AGE_SECONDS,
    REQUIRED_FIELDS,
    TRUSTED_COLLECTOR_SOURCES,
    _parse_iso,
    _trusted_source,
    _valid_metric_value,
    _verify_signature,
    sign_observation,
    write_signed_observations,
)

GEMINI_POOL_ID = "gemini"
GEMINI_COLLECTOR_SOURCE = "collector:antigravity_usage"
GEMINI_EXPECTED_PROVIDER = "google_ai_pro"
GEMINI_EXPECTED_CLIENT_APP = "antigravity"

POOL_IDENTITY_EXPECTATIONS: dict[str, tuple[str, str]] = {
    "gemini": ("google_ai_pro", "antigravity"),
    "work_codex": ("openai_plus", "chatgpt"),
    "deepseek": ("deepseek_api", "deepseek_harness"),
}


def default_antigravity_home() -> Path:
    return Path.home() / ".gemini" / "antigravity"


def read_local_antigravity_account_ref(agy_home: Path | None = None) -> str | None:
    """Derive a non-secret account/installation reference from the local Antigravity installation_id."""
    root = agy_home or default_antigravity_home()
    id_file = root / "installation_id"
    if not id_file.is_file():
        return None
    raw = id_file.read_text(encoding="utf-8", errors="replace").strip()
    if not raw or len(raw) < 8:
        return None
    # Keep a stable short prefix (never exposing full local machine identifiers in remote artifacts)
    return f"antigravity:{raw[:12]}"


def build_signed_gemini_snapshot(
    *,
    five_hour_pct: float,
    weekly_pct: float,
    secret: bytes,
    account_ref: str,
    ttl_seconds: float = 600.0,
    checked_at: datetime | None = None,
    cooldown_until: datetime | None = None,
    observation_basis: str = "antigravity_usage_panel",
) -> dict[str, Any]:
    """Build a canonical, HMAC-SHA256 signed observation row for the `gemini` shared subscription pool."""
    if not account_ref or not account_ref.strip():
        raise ValueError("account_ref is required for verified gemini pool snapshot")
    if not _valid_metric_value(five_hour_pct, "%") or not _valid_metric_value(weekly_pct, "%"):
        raise ValueError("five_hour_pct and weekly_pct must be finite numbers in [0, 100]")
    if type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or not (0 < ttl_seconds <= MAX_AGE_SECONDS):
        raise ValueError(f"ttl_seconds must be within (0, {MAX_AGE_SECONDS}]")

    now_dt = (checked_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    exp_dt = now_dt + timedelta(seconds=float(ttl_seconds))
    row: dict[str, Any] = {
        "pool_id": GEMINI_POOL_ID,
        "provider": GEMINI_EXPECTED_PROVIDER,
        "client_app": GEMINI_EXPECTED_CLIENT_APP,
        "account_ref": account_ref.strip(),
        "source": GEMINI_COLLECTOR_SOURCE,
        "observation_basis": observation_basis.strip() or "antigravity_usage_panel",
        "five_hour_pct": float(five_hour_pct),
        "weekly_pct": float(weekly_pct),
        "checked_at": now_dt.isoformat(timespec="seconds"),
        "expires_at": exp_dt.isoformat(timespec="seconds"),
        "ttl_seconds": float(ttl_seconds),
    }
    if cooldown_until is not None:
        row["cooldown_until"] = cooldown_until.astimezone(timezone.utc).isoformat(timespec="seconds")
    row["signature"] = sign_observation(GEMINI_POOL_ID, row, secret)
    return row


def write_signed_gemini_observations(
    path: Path,
    *,
    five_hour_pct: float,
    weekly_pct: float,
    secret: bytes,
    account_ref: str,
    ttl_seconds: float = 600.0,
    checked_at: datetime | None = None,
    cooldown_until: datetime | None = None,
    observation_basis: str = "antigravity_usage_panel",
) -> dict[str, Any]:
    """Write or update the `gemini` entry in `quota-observations.json` with a fresh HMAC-SHA256 signature."""
    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    row = build_signed_gemini_snapshot(
        five_hour_pct=five_hour_pct,
        weekly_pct=weekly_pct,
        secret=secret,
        account_ref=account_ref,
        ttl_seconds=ttl_seconds,
        checked_at=checked_at,
        cooldown_until=cooldown_until,
        observation_basis=observation_basis,
    )
    # Remove signature before write_signed_observations re-signs cleanly (or write directly)
    existing[GEMINI_POOL_ID] = {k: v for k, v in row.items() if k != "signature"}
    path.parent.mkdir(parents=True, exist_ok=True)
    write_signed_observations(path, existing, secret)
    return row


def validate_pool_snapshot_row(
    *,
    pool_id: str,
    row: Any,
    collector_secret: bytes | None,
    now_ts: float,
    expected_account_ref: str | None = None,
    low_threshold_pct: float = 20.0,
) -> dict[str, Any]:
    """Validate one raw observation row strictly for `pool_id` (fail-closed, preserving original expires_at).

    Returns a structured verdict:
      - `ok: True`, `availability` in ('AVAILABLE', 'LOW', 'EXHAUSTED', 'COOLDOWN'),
        `checked_at` (ISO), `expires_at` (float epoch, strictly from snapshot — never renewed!),
        `source`, `account_ref`, `metrics`.
      - `ok: False`, `code` in ('QUOTA_MISSING', 'QUOTA_UNVERIFIED', 'QUOTA_POOL_MISMATCH',
        'QUOTA_INVALID_TTL', 'QUOTA_EXPIRED', 'QUOTA_UNKNOWN'), `detail`, `expires_at` (if expired).
    """
    if not isinstance(row, dict) or not row:
        return {"ok": False, "code": "QUOTA_MISSING", "detail": f"no observation row for pool {pool_id}"}

    # 1. Collector allowlist + HMAC-SHA256 signature verification
    trusted_src = _trusted_source(pool_id, row.get("source"))
    if trusted_src is None:
        return {
            "ok": False,
            "code": "QUOTA_UNVERIFIED",
            "detail": f"source {row.get('source')!r} not in allowlist for {pool_id}",
        }
    if not _verify_signature(pool_id, row, collector_secret):
        return {
            "ok": False,
            "code": "QUOTA_UNVERIFIED",
            "detail": f"HMAC signature verification failed for pool {pool_id}",
        }

    # 2. Target subscription-pool identity binding verification (anti cross-pool replay)
    declared_pool = str(row.get("pool_id") or "").strip().lower()
    if declared_pool != pool_id:
        return {
            "ok": False,
            "code": "QUOTA_POOL_MISMATCH",
            "detail": f"signed row pool_id {declared_pool!r} does not match target pool {pool_id!r}",
        }
    expected_pair = POOL_IDENTITY_EXPECTATIONS.get(pool_id)
    if expected_pair is not None:
        exp_provider, exp_client = expected_pair
        if str(row.get("provider") or "").strip().lower() != exp_provider:
            return {
                "ok": False,
                "code": "QUOTA_POOL_MISMATCH",
                "detail": f"signed provider {row.get('provider')!r} != expected {exp_provider!r}",
            }
        if str(row.get("client_app") or "").strip().lower() != exp_client:
            return {
                "ok": False,
                "code": "QUOTA_POOL_MISMATCH",
                "detail": f"signed client_app {row.get('client_app')!r} != expected {exp_client!r}",
            }
    account_ref = str(row.get("account_ref") or "").strip()
    if not account_ref:
        return {
            "ok": False,
            "code": "QUOTA_POOL_MISMATCH",
            "detail": "signed snapshot missing non-empty account_ref",
        }
    if expected_account_ref and account_ref != expected_account_ref.strip():
        return {
            "ok": False,
            "code": "QUOTA_POOL_MISMATCH",
            "detail": f"signed account_ref {account_ref!r} != expected {expected_account_ref!r}",
        }

    # 3. Strict checked_at / ttl_seconds / expires_at validation (NEVER extend original expiry!)
    checked_dt = _parse_iso(row.get("checked_at"))
    if checked_dt is None:
        return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": "snapshot missing valid ISO checked_at"}
    checked_ts = checked_dt.timestamp()
    if checked_ts > now_ts + 5.0:
        return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "snapshot checked_at is in the future"}

    ttl_seconds = float(MAX_AGE_SECONDS)
    if "ttl_seconds" in row:
        raw_ttl = row.get("ttl_seconds")
        if type(raw_ttl) not in (int, float) or not math.isfinite(raw_ttl) or not (0 < raw_ttl <= MAX_AGE_SECONDS):
            return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "invalid ttl_seconds in snapshot"}
        ttl_seconds = float(raw_ttl)

    max_allowed_exp = checked_ts + min(ttl_seconds, float(MAX_AGE_SECONDS))
    if "expires_at" in row:
        exp_dt = _parse_iso(row.get("expires_at"))
        if exp_dt is None:
            return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "malformed expires_at in snapshot"}
        exp_ts = exp_dt.timestamp()
        if exp_ts <= checked_ts or exp_ts > checked_ts + float(MAX_AGE_SECONDS) + 1e-6:
            return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "expires_at outside valid (checked_at, checked_at+MAX_AGE]"}
        snapshot_expires_ts = min(exp_ts, max_allowed_exp)
    else:
        snapshot_expires_ts = max_allowed_exp

    # 4. Required metric fields validation
    req_fields = REQUIRED_FIELDS.get(pool_id, ())
    if not req_fields:
        return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": f"no required metrics declared for pool {pool_id}"}
    metrics: dict[str, float] = {}
    for field in req_fields:
        unit = "%" if field.endswith("_pct") else "cny"
        val = row.get(field)
        if not _valid_metric_value(val, unit):
            return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": f"missing or invalid metric field {field}"}
        metrics[field] = float(val)

    # 5. Cooldown check (if snapshot declares an active cooldown_until)
    if "cooldown_until" in row and row.get("cooldown_until"):
        cd_dt = _parse_iso(row.get("cooldown_until"))
        if cd_dt is None:
            return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "malformed cooldown_until"}
        cd_ts = cd_dt.timestamp()
        if cd_ts > now_ts:
            return {
                "ok": True,
                "availability": "COOLDOWN",
                "checked_at": checked_dt.isoformat(),
                "expires_at": cd_ts,
                "source": trusted_src,
                "account_ref": account_ref,
                "metrics": metrics,
            }

    # 6. Original expiry check (re-importing expired snapshot NEVER renews it!)
    if now_ts >= snapshot_expires_ts:
        return {
            "ok": False,
            "code": "QUOTA_EXPIRED",
            "detail": f"snapshot expired at {datetime.fromtimestamp(snapshot_expires_ts, tz=timezone.utc).isoformat()}",
            "checked_at": checked_dt.isoformat(),
            "expires_at": snapshot_expires_ts,
            "source": trusted_src,
            "account_ref": account_ref,
        }

    # 7. Availability derivation for percentage pools (e.g. gemini shared pool)
    min_pct = min(metrics.values())
    if min_pct <= 0.0:
        avail = "EXHAUSTED"
    elif min_pct <= float(low_threshold_pct):
        avail = "LOW"
    else:
        avail = "AVAILABLE"

    return {
        "ok": True,
        "availability": avail,
        "checked_at": checked_dt.isoformat(),
        "expires_at": snapshot_expires_ts,
        "source": trusted_src,
        "account_ref": account_ref,
        "metrics": metrics,
    }


def read_and_validate_pool_snapshot(
    observations_path: Path,
    *,
    pool_id: str,
    collector_secret: bytes | None,
    now_ts: float,
    expected_account_ref: str | None = None,
    low_threshold_pct: float = 20.0,
) -> dict[str, Any]:
    """Load `observations_path` from disk and validate the target `pool_id` row strictly."""
    try:
        with Path(observations_path).open("rb") as fh:
            data = json.loads(fh.read(65536))
        if not isinstance(data, dict):
            return {"ok": False, "code": "QUOTA_MISSING", "detail": "observations file is not a JSON object"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "QUOTA_MISSING", "detail": f"unable to read observations file: {exc}"}
    return validate_pool_snapshot_row(
        pool_id=pool_id,
        row=data.get(pool_id),
        collector_secret=collector_secret,
        now_ts=now_ts,
        expected_account_ref=expected_account_ref,
        low_threshold_pct=low_threshold_pct,
    )
