"""Signed shared-pool quota snapshot validator and collectors (M2 + DeepSeek balance API).

Contract:
- `gemini` (`collector:antigravity_usage`): signed gate infrastructure / Owner-verified snapshot path
  (Antigravity does not expose a documented local quota API; `~/.gemini/antigravity/installation_id`
  only supplies `account_ref`, while quota percentages come from Owner-verified / external snapshots).
- `deepseek` (`collector:deepseek_wallet`): automated collector calling the official DeepSeek endpoint
  `GET https://api.deepseek.com/user/balance` with `DEEPSEEK_API_KEY` and strict `Decimal` parsing.
- Both bind explicit subscription-pool identity (`pool_id`, `provider`, `client_app`, `account_ref`)
  inside the HMAC-SHA256 signed payload so snapshots cannot be replayed across pools or forged.
- Preserves each snapshot's original `checked_at` and `expires_at` strictly; re-importing never extends TTL.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.client import IncompleteRead
import hmac
import json
import math
import socket
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..quota_center import (
    MAX_AGE_SECONDS,
    POOL_IDENTITY_EXPECTATIONS,
    ObservationSuperseded,
    REQUIRED_FIELDS,
    _parse_iso,
    _trusted_source,
    _valid_metric_value,
    _verify_signature,
    matches_quota_binding,
    permits_inapplicable_window,
    sign_observation,
    update_signed_pool_observation,
)

GEMINI_POOL_ID = "gemini"
GEMINI_COLLECTOR_SOURCE = "collector:antigravity_usage"
GEMINI_EXPECTED_PROVIDER = "google_ai_pro"
GEMINI_EXPECTED_CLIENT_APP = "antigravity"

DEEPSEEK_POOL_ID = "deepseek"
DEEPSEEK_COLLECTOR_SOURCE = "collector:deepseek_wallet"
DEEPSEEK_EXPECTED_PROVIDER = "deepseek_api"
DEEPSEEK_EXPECTED_CLIENT_APP = "deepseek_harness"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
DEEPSEEK_API_KEY_ENV = "DEEPSEEK_API_KEY"
SUPPORTED_DEEPSEEK_CURRENCIES = frozenset({"CNY"})
MAX_DEEPSEEK_RESPONSE_BYTES = 65536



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
    if type(ttl_seconds) not in (int, float) or not (0 < ttl_seconds <= MAX_AGE_SECONDS):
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
    """Atomically write or update the `gemini` entry in `quota-observations.json`, preserving sibling pools."""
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
    unsigned_row = {k: v for k, v in row.items() if k != "signature"}
    return update_signed_pool_observation(Path(path), GEMINI_POOL_ID, unsigned_row, secret)


class _NoRedirect(HTTPRedirectHandler):
    """Block HTTP 3xx redirects so Bearer API keys are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except OSError:
                pass
        raise HTTPError(newurl, code, f"HTTP redirect ({code}) blocked for Bearer token safety", headers, None)


def _parse_non_negative_decimal(raw: Any, field_name: str) -> Decimal:
    """Strictly parse a monetary value as a finite non-negative Decimal from a string."""
    if type(raw) is not str:
        raise ValueError(f"{field_name} must be a decimal string, not {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise ValueError(f"{field_name} is empty")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} is not a valid decimal: {raw!r}") from exc
    if not value.is_finite() or value < Decimal("0"):
        raise ValueError(f"{field_name} must be finite and non-negative")
    return value


def parse_deepseek_balance_payload(
    payload: Any,
    *,
    target_currency: str = "CNY",
) -> dict[str, Any]:
    """Validate and parse official GET /user/balance JSON using Decimal only."""
    if not isinstance(target_currency, str) or not target_currency.strip():
        raise ValueError(f"unsupported target currency {target_currency!r}: V1 deepseek gate supports CNY only (currency conversion disabled)")
    currency = target_currency.strip().upper()
    if currency not in SUPPORTED_DEEPSEEK_CURRENCIES:
        raise ValueError(f"unsupported target currency {target_currency!r}: V1 deepseek gate supports CNY only (currency conversion disabled)")
    if not isinstance(payload, dict):
        raise ValueError("response payload must be a JSON object")

    is_available = payload.get("is_available")
    if type(is_available) is not bool:
        raise ValueError("is_available must be a boolean")

    infos = payload.get("balance_infos")
    if not isinstance(infos, list):
        raise ValueError("balance_infos must be a list")

    balances: dict[str, dict[str, str]] = {}
    for entry in infos:
        if not isinstance(entry, dict):
            raise ValueError("balance_infos item must be an object")
        cur_raw = entry.get("currency")
        if not isinstance(cur_raw, str) or not cur_raw.strip():
            raise ValueError("currency must be a non-empty string")
        cur = cur_raw.strip().upper()
        if cur in balances:
            raise ValueError(f"duplicate currency entry: {cur}")
        total = _parse_non_negative_decimal(entry.get("total_balance"), "total_balance")
        granted = (
            _parse_non_negative_decimal(entry.get("granted_balance"), "granted_balance")
            if entry.get("granted_balance") is not None
            else Decimal("0")
        )
        topped_up = (
            _parse_non_negative_decimal(entry.get("topped_up_balance"), "topped_up_balance")
            if entry.get("topped_up_balance") is not None
            else Decimal("0")
        )
        balances[cur] = {
            "total_balance": format(total, "f"),
            "granted_balance": format(granted, "f"),
            "topped_up_balance": format(topped_up, "f"),
        }

    target_entry = balances.get(currency)
    target_total = Decimal(target_entry["total_balance"]) if target_entry is not None else None
    return {
        "is_available": is_available,
        "target_currency": currency,
        "target_total": target_total,
        "balances": balances,
    }


def _retryable_deepseek_read(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code in (500, 502, 503, 504)
    cause = exc.reason if isinstance(exc, URLError) else exc
    return isinstance(cause, (TimeoutError, ConnectionError, IncompleteRead)) or (
        isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN
    )


def _deepseek_read_error(exc: Exception) -> tuple[str, str]:
    # Report fixed diagnostics only. A proxy, HTTP body or injected fetcher can include secrets.
    if isinstance(exc, HTTPError):
        code = exc.code
        category = {
            401: "QUOTA_AUTH", 403: "QUOTA_AUTH", 429: "QUOTA_RATE_LIMITED",
        }.get(code, "QUOTA_PROVIDER_UNAVAILABLE" if code >= 500 else "QUOTA_HTTP")
        return category, f"HTTPError: HTTP {code}"
    if isinstance(exc, json.JSONDecodeError):
        return "QUOTA_INVALID_RESPONSE", "Balance response is not JSON"
    if isinstance(exc, (ValueError, OverflowError)):
        return "QUOTA_INVALID_RESPONSE", "Invalid DeepSeek balance request or response"
    cause = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(cause, TimeoutError):
        return "QUOTA_TIMEOUT", "Balance request timed out"
    if isinstance(cause, IncompleteRead):
        return "QUOTA_PROVIDER_UNAVAILABLE", "DeepSeek balance response was incomplete"
    return "QUOTA_PROVIDER_UNAVAILABLE", "DeepSeek balance request failed"


def fetch_deepseek_balance_http(
    api_key: str,
    *,
    api_url: str = DEEPSEEK_BALANCE_URL,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Call official GET /user/balance with Bearer API key (stdlib only, no redirects)."""
    if not isinstance(api_key, str) or not api_key.strip() or not api_key.isascii():
        raise ValueError("DEEPSEEK_API_KEY is missing or invalid")
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    target = urlparse(api_url)
    local = target.hostname in ("127.0.0.1", "localhost", "::1")
    if api_url != DEEPSEEK_BALANCE_URL and not (
        local and target.scheme == "http" and target.path == "/user/balance"
        and not any((target.username, target.password, target.query, target.fragment, target.params))
    ):
        raise ValueError("DeepSeek balance requires the official HTTPS URL or an isolated loopback fixture")
    req = Request(
        api_url,
        method="GET",
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Accept": "application/json",
            "User-Agent": "MeowAI-DevTeam-QuotaCollector/1.0",
        },
    )
    opener = build_opener(_NoRedirect(), ProxyHandler({})) if local else build_opener(_NoRedirect())
    deadline = time.monotonic() + float(timeout_seconds)
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("balance request timed out")
        try:
            with opener.open(req, timeout=min(8.0, remaining)) as resp:
                if resp.getcode() != 200:
                    raise RuntimeError("unexpected balance HTTP status")
                raw = resp.read(MAX_DEEPSEEK_RESPONSE_BYTES + 1)
                if len(raw) > MAX_DEEPSEEK_RESPONSE_BYTES:
                    raise ValueError("response body exceeds maximum size")
            return json.loads(raw.decode("utf-8"))
        except (URLError, OSError, IncompleteRead) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            if attempt or not _retryable_deepseek_read(exc) or deadline - time.monotonic() <= 0.5:
                raise
            time.sleep(0.5)



def _wallet_tag(secret: bytes, api_key: str) -> str:
    # Credential continuity only. Never treat this as a Harness login identity.
    return hmac.digest(secret, b"meowai:wallet-query:v1:" + api_key.strip().encode(), "sha256").hex()


def wallet_query_status(path: Path | None, *, key: str | None, secret: bytes | None, now: float) -> dict:
    """Read only the locally signed wallet evidence. No network, credentials or tags returned."""
    if not key:
        return {"code": "KEY_MISSING"}
    if not path or not secret:
        return {"code": "QUOTA_MISSING"}
    try:
        with Path(path).open("rb") as stream:
            data = json.loads(stream.read(65537))
        row = data.get(DEEPSEEK_POOL_ID) if isinstance(data, dict) else None
        verdict = validate_pool_snapshot_row(pool_id=DEEPSEEK_POOL_ID, row=row,
                                             collector_secret=secret, now_ts=now)
        if not verdict["ok"]:
            return {"code": verdict["code"]}
        if verdict["availability"] == "COOLDOWN":
            return {"code": "QUOTA_COOLDOWN"}
        tag = row.get("wallet_query_tag")
        if not isinstance(tag, str) or not tag:
            return {"code": "REFRESH_REQUIRED"}
        if not hmac.compare_digest(tag.encode(), _wallet_tag(secret, key).encode()):
            return {"code": "KEY_CHANGED"}
        if row.get("currency") != "CNY" or "balance_cny" not in verdict["metrics"]:
            return {"code": "QUOTA_UNKNOWN"}
        return {"code": "CURRENT", "balance_cny": verdict["metrics"]["balance_cny"],
                "availability": verdict["availability"], "expires_at": verdict["expires_at"]}
    except (OSError, ValueError, TypeError, OverflowError):
        return {"code": "QUOTA_UNVERIFIED"}


def collect_and_write_deepseek_observation(
    observations_path: Path,
    *,
    api_key: str,
    secret: bytes,
    account_ref: str = "deepseek:wallet",
    target_currency: str = "CNY",
    ttl_seconds: float = 120.0,
    timeout_seconds: float = 10.0,
    api_url: str = DEEPSEEK_BALANCE_URL,
    checked_at: datetime | None = None,
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fetch official DeepSeek balance and atomically persist a signed fail-closed observation."""
    if not isinstance(account_ref, str) or not account_ref.strip():
        raise ValueError("account_ref is required for deepseek pool observation")
    clean_account_ref = account_ref.strip()
    if type(ttl_seconds) not in (int, float) or not (0 < ttl_seconds <= MAX_AGE_SECONDS):
        raise ValueError(f"ttl_seconds must be within (0, {MAX_AGE_SECONDS}]")
    if not isinstance(target_currency, str) or target_currency.strip().upper() not in SUPPORTED_DEEPSEEK_CURRENCIES:
        raise ValueError(
            f"unsupported target currency {target_currency!r}: V1 deepseek gate supports CNY only (currency conversion disabled)"
        )
    currency = target_currency.strip().upper()
    if not isinstance(secret, (bytes, bytearray)) or not secret:
        raise ValueError("collector secret must be non-empty bytes")

    if checked_at is None:
        now_dt = datetime.now(timezone.utc)
    elif checked_at.tzinfo is None:
        now_dt = checked_at.replace(tzinfo=timezone.utc)
    else:
        now_dt = checked_at.astimezone(timezone.utc)
    exp_dt = now_dt + timedelta(seconds=float(ttl_seconds))

    base_row: dict[str, Any] = {
        "pool_id": DEEPSEEK_POOL_ID,
        "provider": DEEPSEEK_EXPECTED_PROVIDER,
        "client_app": DEEPSEEK_EXPECTED_CLIENT_APP,
        "account_ref": clean_account_ref,
        "source": DEEPSEEK_COLLECTOR_SOURCE,
        "observation_basis": "deepseek_official_balance_api",
        "wallet_query_tag": _wallet_tag(secret, api_key) if api_key else "",
        "currency": currency,
        "checked_at": now_dt.isoformat(timespec="seconds"),
        "expires_at": exp_dt.isoformat(timespec="seconds"),
        "ttl_seconds": float(ttl_seconds),
    }

    active_fetcher = fetcher or fetch_deepseek_balance_http
    try:
        raw_payload = active_fetcher(
            api_key,
            api_url=api_url,
            timeout_seconds=timeout_seconds,
        )
        parsed = parse_deepseek_balance_payload(raw_payload, target_currency=currency)
    except (OSError, ValueError, RuntimeError, IncompleteRead) as exc:
        err_code, err_msg = _deepseek_read_error(exc)
        err_row = {
            **base_row,
            "is_available": False,
            "error": err_msg,
            "error_code": err_code,
        }
        try:
            signed_row = update_signed_pool_observation(Path(observations_path), DEEPSEEK_POOL_ID, err_row, secret)
        except ObservationSuperseded:
            return {"ok": False, "persisted": False, "code": "QUOTA_STALE",
                    "error": "quota observation superseded by a newer sample"}
        return {
            "ok": False,
            "persisted": True,
            "error": err_msg,
            "code": err_code,
            "row": signed_row,
        }

    row: dict[str, Any] = {
        **base_row,
        "is_available": parsed["is_available"],
        "balances": parsed["balances"],
    }
    if "CNY" in parsed["balances"]:
        cny_str = parsed["balances"]["CNY"]["total_balance"]
        row["balance_cny"] = float(Decimal(cny_str))
        row["balance_cny_decimal"] = cny_str
    if "USD" in parsed["balances"]:
        usd_str = parsed["balances"]["USD"]["total_balance"]
        row["balance_usd"] = float(Decimal(usd_str))
        row["balance_usd_decimal"] = usd_str
    missing_target = parsed["target_total"] is None
    err_msg: str | None = None
    err_code: str | None = None
    if missing_target:
        if "USD" in parsed["balances"]:
            err_msg = "missing target currency CNY (USD-only wallet is isolated and not converted)"
            err_code = "QUOTA_CURRENCY_UNSUPPORTED"
        else:
            err_msg = f"missing target currency {currency}"
            err_code = "QUOTA_UNKNOWN"
        row["error"] = err_msg

    try:
        signed_row = update_signed_pool_observation(Path(observations_path), DEEPSEEK_POOL_ID, row, secret)
    except ObservationSuperseded:
        return {"ok": False, "persisted": False, "code": "QUOTA_STALE",
                "error": "quota observation superseded by a newer sample"}
    out: dict[str, Any] = {
        "ok": bool(parsed["is_available"] and not missing_target),
        "persisted": True,
        "is_available": parsed["is_available"],
        "target_currency": currency,
        "target_total": format(parsed["target_total"], "f") if not missing_target else None,
        "row": signed_row,
    }
    if err_msg is not None:
        out["error"] = err_msg
    if err_code is not None:
        out["code"] = err_code
    return out


def validate_pool_snapshot_row(
    *,
    pool_id: str,
    row: Any,
    collector_secret: bytes | None,
    now_ts: float,
    expected_account_ref: str | None = None,
    require_attested_identity: bool = False,
    low_threshold_pct: float = 20.0,
    low_threshold_cny: float = 5.0,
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
    if require_attested_identity and not matches_quota_binding(pool_id, row, expected_account_ref):
        return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": "missing verified quota account binding"}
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
    if checked_ts > now_ts + (0.0 if require_attested_identity else 5.0):
        return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "snapshot checked_at is in the future"}

    ttl_seconds = float(MAX_AGE_SECONDS)
    if "ttl_seconds" in row:
        raw_ttl = row.get("ttl_seconds")
        if type(raw_ttl) not in (int, float) or not (0 < raw_ttl <= MAX_AGE_SECONDS):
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

    # Cash balances expire by TTL. Only percentage pools have reset windows.
    if require_attested_identity and pool_id != DEEPSEEK_POOL_ID:
        for field in ("five_hour_reset_at", "weekly_reset_at"):
            if field == "five_hour_reset_at" and permits_inapplicable_window(pool_id, row):
                continue
            reset = _parse_iso(row.get(field))
            if reset is None:
                return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": f"missing {field}"}
            snapshot_expires_ts = min(snapshot_expires_ts, reset.timestamp())

    # 4. DeepSeek collector error / is_available flag checks & required metric fields validation
    if row.get("error"):
        return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": "collector error: unusable observation"}
    if pool_id == DEEPSEEK_POOL_ID:
        if "is_available" in row and type(row.get("is_available")) is not bool:
            return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": "invalid non-boolean is_available"}

    req_fields = REQUIRED_FIELDS.get(pool_id, ())
    if not req_fields:
        return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": f"no required metrics declared for pool {pool_id}"}
    metrics: dict[str, float] = {}
    if pool_id == DEEPSEEK_POOL_ID and row.get("is_available") is False:
        for field in req_fields:
            val = row.get(field)
            if _valid_metric_value(val, "cny"):
                metrics[field] = float(val)
    else:
        for field in req_fields:
            if require_attested_identity and field == "five_hour_pct" and permits_inapplicable_window(pool_id, row):
                continue
            unit = "%" if field.endswith("_pct") else "cny"
            val = row.get(field)
            if not _valid_metric_value(val, unit):
                return {"ok": False, "code": "QUOTA_UNKNOWN", "detail": f"missing or invalid metric field {field}"}
            metrics[field] = float(val)

    # 5. Cooldown check (if snapshot declares an active cooldown_until)
    if "cooldown_until" in row:
        cd_dt = _parse_iso(row.get("cooldown_until"))
        if cd_dt is None:
            return {"ok": False, "code": "QUOTA_INVALID_TTL", "detail": "malformed cooldown_until"}
        cd_ts = cd_dt.timestamp()
        # Formal admission never accepts an expired observation, even to report
        # COOLDOWN. Legacy mode also uses this timestamp as a non-overridable
        # deny deadline, so retain that later denial where overrides are enabled.
        deny_expiry = min(cd_ts, snapshot_expires_ts) if require_attested_identity else cd_ts
        if deny_expiry > now_ts:
            return {
                "ok": True,
                "availability": "COOLDOWN",
                "checked_at": checked_dt.isoformat(),
                "expires_at": deny_expiry,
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

    # 7. Availability derivation
    if pool_id == DEEPSEEK_POOL_ID:
        if row.get("is_available") is False:
            return {
                "ok": True,
                "availability": "EXHAUSTED",
                "checked_at": checked_dt.isoformat(),
                "expires_at": snapshot_expires_ts,
                "source": trusted_src,
                "account_ref": account_ref,
                "metrics": metrics,
            }
        bal = metrics["balance_cny"]
        if bal <= 0.0:
            avail = "EXHAUSTED"
        elif bal <= float(low_threshold_cny):
            avail = "LOW"
        else:
            avail = "AVAILABLE"
    else:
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
    direct_rows: dict | None = None,
    pool_id: str,
    collector_secret: bytes | None,
    now_ts: float,
    expected_account_ref: str | None = None,
    require_attested_identity: bool = False,
    low_threshold_pct: float = 20.0,
    low_threshold_cny: float = 5.0,
) -> dict[str, Any]:
    """Load `observations_path` from disk and validate the target `pool_id` row strictly."""
    try:
        if direct_rows is not None:
            data = direct_rows.copy()
        else:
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
        require_attested_identity=require_attested_identity,
        low_threshold_pct=low_threshold_pct,
        low_threshold_cny=low_threshold_cny,
    )
