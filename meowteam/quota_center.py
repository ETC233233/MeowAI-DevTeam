"""Read-only quota observations with cross-process locking, HMAC key rotation, and strict validation.

Hardened for Issue #11 / PR #13 (F1-F7):
- F3 (Cross-process safety): `update_signed_pool_observation` acquires a cross-process
  OS file lock (`msvcrt` on Windows, `fcntl.flock` on POSIX) around read-modify-replace,
  uses `fsync` + atomic `os.replace` with transient Windows retry, and raises
  `CorruptObservationFileError` on corrupt/unreadable JSON instead of wiping other pools.
- F4 (Key rotation): supports `key_id` inside signed observations and multi-key
  `collector_keys: dict[str, bytes]` verification alongside single `collector_secret`.
- F5 (Bounded capacity): raises read cap from 64 KiB to `MAX_OBSERVATIONS_BYTES` (1 MiB)
  with compact JSON writes; oversized files fail closed (`status="oversized"`) without
  clearing or truncating data.
- F2 (Account trust root): observation JSON NEVER self-certifies `CONNECTED`; only
  reports raw `account_binding.api_account_id` for BudgetGate to verify against Owner's
  `account_bindings` table.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
from tempfile import mkstemp
import time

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
MAX_OBSERVATIONS_BYTES = 1_048_576  # 1 MiB bounded read limit (F5)

TRUSTED_COLLECTOR_SOURCES = {
    "gemini": frozenset({"collector:antigravity_usage"}),
    "antigravity_claude_gpt": frozenset({"collector:antigravity_usage"}),
    "deepseek": frozenset({"collector:deepseek_wallet"}),
    "work_codex": frozenset({"collector:openai_usage"}),
    "dot": frozenset(),
}

REQUIRED_FIELDS = {
    "gemini": ("five_hour_pct", "weekly_pct"),
    "antigravity_claude_gpt": ("five_hour_pct", "weekly_pct"),
    "deepseek": ("balance_cny",),
    "work_codex": ("five_hour_pct", "weekly_pct"),
    "dot": (),
}


class CorruptObservationFileError(ValueError):
    """Raised when an existing observations file is unreadable, corrupt, or oversized."""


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
    if not dec.is_finite() or not (Decimal("0") <= dec <= Decimal("1000000000000000")):
        return None
    return dec


def sign_observation(pool: str, row: dict, secret: bytes, *, key_id: str | None = None) -> str:
    """Compute canonical HMAC-SHA256 signature for one pool observation row."""
    if not isinstance(secret, (bytes, bytearray)) or not secret:
        raise ValueError("collector secret must be non-empty bytes")
    payload = {"pool": pool, **{k: v for k, v in row.items() if k != "signature"}}
    if key_id is not None:
        payload["key_id"] = key_id
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hmac.new(bytes(secret), canonical, hashlib.sha256).hexdigest()


@contextmanager
def _observation_lock(target: Path, *, timeout: float = 10.0):
    """Cross-process exclusive lock for quota_observations.json (Windows + POSIX)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / f".{target.name}.lock"
    with lock_path.open("a+b") as lock_file:
        # Ensure at least 1 byte exists for Windows byte-range locking.
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + timeout
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out acquiring observation lock {lock_path}")
                    time.sleep(0.01)
            try:
                yield
            finally:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, data: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_OBSERVATIONS_BYTES:
        raise CorruptObservationFileError(
            f"serialized observations ({len(encoded)} bytes) exceed limit {MAX_OBSERVATIONS_BYTES}"
        )
    fd, tmp_name = mkstemp(prefix=".quota-obs-", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                tmp_path.replace(target)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt < 4:
                    time.sleep(0.05)
        if last_err is not None:
            raise last_err
    finally:
        tmp_path.unlink(missing_ok=True)


def write_signed_observations(
    path: Path,
    observations: dict,
    secret: bytes,
    *,
    key_id: str | None = None,
) -> None:
    """Trusted collector write helper: signs every pool row and writes atomically under lock."""
    target = Path(path)
    signed = {}
    for pool, row in observations.items():
        if isinstance(row, dict):
            row_to_sign = {**row, "key_id": key_id} if key_id is not None else dict(row)
            signed[pool] = {**row_to_sign, "signature": sign_observation(pool, row_to_sign, secret)}
        else:
            signed[pool] = row
    with _observation_lock(target):
        _atomic_write_json(target, signed)


def update_signed_pool_observation(
    path: Path,
    pool: str,
    row: dict,
    secret: bytes,
    *,
    key_id: str | None = None,
) -> None:
    """Atomically sign and update a single pool entry under cross-process lock.

    Never wipes or overwrites existing pools if the file is unreadable, corrupt, or oversized.
    """
    target = Path(path)
    with _observation_lock(target):
        existing: dict = {}
        if target.exists():
            try:
                with target.open("rb") as fd:
                    raw = fd.read(MAX_OBSERVATIONS_BYTES + 1)
            except OSError as exc:
                raise CorruptObservationFileError(f"failed reading observations file: {exc}") from exc
            if len(raw) > MAX_OBSERVATIONS_BYTES:
                raise CorruptObservationFileError(
                    f"existing observations file exceeds {MAX_OBSERVATIONS_BYTES} bytes"
                )
            if raw.strip():
                try:
                    loaded = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise CorruptObservationFileError(f"corrupt observations JSON: {exc}") from exc
                if not isinstance(loaded, dict):
                    raise CorruptObservationFileError("observations JSON root must be an object")
                existing = loaded
        row_to_sign = {**row, "key_id": key_id} if key_id is not None else dict(row)
        existing[pool] = {**row_to_sign, "signature": sign_observation(pool, row_to_sign, secret)}
        _atomic_write_json(target, existing)


def _verify_signature(
    pool: str,
    row: dict,
    *,
    collector_secret: bytes | None = None,
    collector_keys: dict[str, bytes] | None = None,
) -> bool:
    sig = row.get("signature")
    if not isinstance(sig, str) or len(sig) != 64:
        return False
    row_key_id = row.get("key_id")
    candidate_secret: bytes | None = None
    if isinstance(row_key_id, str) and row_key_id.strip():
        if collector_keys and row_key_id in collector_keys:
            candidate_secret = collector_keys[row_key_id]
        elif collector_secret and not collector_keys:
            candidate_secret = collector_secret
    else:
        candidate_secret = collector_secret
        if candidate_secret is None and collector_keys and len(collector_keys) == 1:
            candidate_secret = next(iter(collector_keys.values()))

    if not candidate_secret:
        return False
    try:
        expected = sign_observation(pool, row, candidate_secret)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, sig)


def read_quota_center(
    path: Path,
    *,
    now: datetime | None = None,
    collector_secret: bytes | None = None,
    collector_keys: dict[str, bytes] | None = None,
) -> dict:
    """Read and validate quota observations from disk (strictly fail-closed)."""
    now = datetime.now(timezone.utc) if now is None else now
    oversized = False
    corrupt = False
    data: dict = {}
    target = Path(path)
    if target.exists():
        try:
            with target.open("rb") as fd:
                raw = fd.read(MAX_OBSERVATIONS_BYTES + 1)
            if len(raw) > MAX_OBSERVATIONS_BYTES:
                oversized = True
            else:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    data = parsed
                else:
                    corrupt = True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            corrupt = True

    groups = []
    for key, title, provider, plan, models, default_source_hint, fields in GROUPS:
        if oversized:
            groups.append({
                "id": key, "title": title, "provider": provider, "plan": plan, "models": models,
                "source": None, "source_hint": default_source_hint, "checked_at": None,
                "expires_at": None, "ttl_seconds": float(MAX_AGE_SECONDS), "status": "oversized",
                "currency": "CNY" if key == "deepseek" else None, "is_available": None,
                "account_binding": None, "metrics": [],
            })
            continue
        if corrupt:
            groups.append({
                "id": key, "title": title, "provider": provider, "plan": plan, "models": models,
                "source": None, "source_hint": default_source_hint, "checked_at": None,
                "expires_at": None, "ttl_seconds": float(MAX_AGE_SECONDS), "status": "corrupt",
                "currency": "CNY" if key == "deepseek" else None, "is_available": None,
                "account_binding": None, "metrics": [],
            })
            continue

        row = data.get(key)
        row = row if isinstance(row, dict) else {}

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
        sig_valid = _verify_signature(
            key, row, collector_secret=collector_secret, collector_keys=collector_keys,
        )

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

        is_available = row.get("is_available")
        if not isinstance(is_available, bool):
            is_available = None

        # Raw account metadata only — NEVER self-certifies CONNECTED (BudgetGate verifies via Owner DB)
        binding_raw = row.get("account_binding")
        if isinstance(binding_raw, dict):
            api_acct = binding_raw.get("api_account_id")
            api_acct = api_acct.strip() if isinstance(api_acct, str) and api_acct.strip() else None
            agent_acct = binding_raw.get("agent_account_id")
            agent_acct = agent_acct.strip() if isinstance(agent_acct, str) and agent_acct.strip() else None
            account_binding = {
                "api_account_id": api_acct,
                "agent_account_id": agent_acct,
            }
        else:
            account_binding = None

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
            "metrics": metrics,
        })
    return {"groups": groups}
