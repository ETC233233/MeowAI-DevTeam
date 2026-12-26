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

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import threading
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

GROUPS = (
    ("gemini", "Gemini · 共享额度", "Antigravity", "Google AI Pro", "Gemini Neon、Gemini Hydrogen",
     "Antigravity / Models & Usage", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("antigravity_claude_gpt", "Claude 与 GPT · 共享额度", "Antigravity", "Google AI Pro",
     "Claude（按需逐单审批）、经 Owner 确认绑定关系的 Antigravity GPT",
     "Antigravity / Models & Usage", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
    ("deepseek", "DeepSeek · 钱包", "DeepSeek Harness", "账户钱包", "DeepSeek V4.1 Flash",
     "Harness 客户端余额面板", (("balance_cny", "钱包余额", "CNY"), ("today_cny", "今日已用", "CNY"))),
    ("work_codex", "Codex · 账户用量", "OpenAI", "ChatGPT Plus", "Codex 产品额度",
     "Codex App Server", (("five_hour_pct", "5 小时剩余", "%"), ("weekly_pct", "本周剩余", "%"))),
)

MAX_AGE_SECONDS = 900

# The writer, V1 validator and budget reader must agree on exactly which
# provider/client owns each pool. A signature authenticates all the claims in
# a row, but does not establish that those claims match its requested pool.
POOL_IDENTITY_EXPECTATIONS: dict[str, tuple[str, str]] = {
    "gemini": ("google_ai_pro", "antigravity"),
    "antigravity_claude_gpt": ("google_ai_pro", "antigravity"),
    "work_codex": ("openai_plus", "chatgpt"),
    "deepseek": ("deepseek_api", "deepseek_harness"),
}

# Controlled collector source registry (allowlist per pool).
# Manual, fixture, self-reported, or arbitrary strings are rejected as unverified.
TRUSTED_COLLECTOR_SOURCES = {
    "gemini": frozenset({"collector:antigravity_usage"}),
    "antigravity_claude_gpt": frozenset({"collector:antigravity_usage"}),
    "deepseek": frozenset({"collector:deepseek_wallet"}),
    "work_codex": frozenset({"collector:openai_usage"}),
}

# Required metric fields per pool (all must be present and valid for status="snapshot").
REQUIRED_FIELDS = {
    "gemini": ("five_hour_pct", "weekly_pct"),
    "antigravity_claude_gpt": ("five_hour_pct", "weekly_pct"),
    "deepseek": ("balance_cny",),
    "work_codex": ("five_hour_pct", "weekly_pct"),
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


def _valid_metric_value(value, unit: str) -> bool:
    if type(value) not in (int, float):
        return False
    upper = 100 if unit == "%" else 1_000_000_000
    return 0 <= value <= upper


def sign_observation(pool: str, row: dict, secret: bytes) -> str:
    """Compute canonical HMAC-SHA256 signature for one pool observation row."""
    if not isinstance(secret, (bytes, bytearray)) or not secret:
        raise ValueError("collector secret must be non-empty bytes")
    if "pool" in row:
        # Reserved signature domain. Do not permit row contents to shadow it.
        raise ValueError("observation contains reserved signature domain field")
    payload = {"pool": pool, **{k: v for k, v in row.items() if k != "signature"}}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hmac.new(bytes(secret), canonical, hashlib.sha256).hexdigest()


def write_signed_observations(path: Path, observations: dict, secret: bytes) -> None:
    """Trusted collector write helper: signs every pool row before writing JSON."""
    signed = {}
    for pool, row in observations.items():
        if isinstance(row, dict):
            signed[pool] = {**row, "signature": sign_observation(pool, row, secret)}
        else:
            signed[pool] = row
    Path(path).write_text(json.dumps(signed, ensure_ascii=False), encoding="utf-8")


_IN_PROCESS_LOCKS_GUARD = threading.Lock()
_IN_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _IN_PROCESS_LOCKS_GUARD:
        lock = _IN_PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _IN_PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _observation_file_lock(path: Path, timeout_seconds: float = 10.0):
    """Cross-thread + cross-process advisory lock protecting observation read-modify-write."""
    target = Path(path)
    thread_lock = _get_path_lock(target)
    if not thread_lock.acquire(timeout=float(timeout_seconds)):
        raise TimeoutError(f"timed out waiting for in-process observation lock on {target}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(f"{target}.lock")
        with lock_path.open("a+b") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fd = fh.fileno()
            deadline = time.monotonic() + float(timeout_seconds)
            acquired = False
            while not acquired:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError as exc:
                    if os.name != "nt" and exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out waiting for observation lock {lock_path}") from exc
                    time.sleep(0.01)
            try:
                yield
            finally:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        thread_lock.release()


class ObservationSuperseded(ValueError):
    """The collector read completed after a newer snapshot was published."""


def update_signed_pool_observation(path: Path, pool: str, row: dict, secret: bytes) -> dict:
    """Update a signed observation without wiping sibling pools."""
    return update_signed_pool_observations(path, {pool: row}, secret)[pool]


def update_signed_pool_observations(path: Path, rows: dict[str, dict], secret: bytes) -> dict:
    """Atomically sign observations without wiping sibling pools.

    Protected by both an in-process per-path lock and an OS-level `<path>.lock` file lock
    across the entire read -> modify -> temp-write -> os.replace cycle.
    Raises ValueError if an existing observations file is corrupt or not a JSON object.
    """
    if not rows or any(not isinstance(row, dict) for row in rows.values()):
        raise ValueError("observations must contain pool rows")
    target = Path(path)
    with _observation_file_lock(target):
        if target.exists():
            try:
                raw_text = target.read_text(encoding="utf-8")
                loaded = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f"corrupt observations file {target}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError(f"observations file {target} must contain a JSON object")
            data = dict(loaded)
        else:
            data = {}

        target.parent.mkdir(parents=True, exist_ok=True)
        signed_rows = {pool: {**row, "signature": sign_observation(pool, row, secret)}
                       for pool, row in rows.items()}
        # Slow collectors can return after a newer read. The lock orders
        # publication, not capture. Equal capture timestamps also cannot
        # increase availability, extend expiry or switch identity.
        for pool, row in signed_rows.items():
            previous = data.get(pool)
            if not isinstance(previous, dict) or not _verify_signature(pool, previous, secret):
                continue
            old_checked, new_checked = _parse_iso(previous.get("checked_at")), _parse_iso(row.get("checked_at"))
            if old_checked is None or new_checked is None:
                continue
            if new_checked < old_checked:
                raise ObservationSuperseded(f"out-of-order quota observation for {pool}")
            if new_checked == old_checked and row["signature"] != previous["signature"]:
                older, newer = (_same_stamp_fence(pool, candidate, secret, old_checked)
                                for candidate in (previous, row))
                formal = "identity_basis" in previous or "identity_basis" in row
                if (increases_quota_fence(older, newer, strict=formal)
                        or (not formal and older[0] == 0 and newer[0] is None)):
                    raise ObservationSuperseded(f"conflicting same-timestamp quota observation for {pool}")
        data.update(signed_rows)

        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False))
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(10):
                try:
                    os.replace(tmp_path, target)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.005)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return signed_rows


def _verify_signature(pool: str, row: dict, secret: bytes | None) -> bool:
    if not secret:
        return False
    sig = row.get("signature")
    if not isinstance(sig, str) or len(sig) != 64 or not sig.isascii():
        return False
    try:
        expected = sign_observation(pool, row, secret)
    except (TypeError, ValueError, OverflowError):
        return False
    return hmac.compare_digest(expected, sig)


IDENTITY_BASES = {
    "gemini": "antigravity_local_account",
    "antigravity_claude_gpt": "antigravity_local_account",
    "work_codex": "codex_app_server",
    "deepseek": "harness_profile",
}


def matches_quota_binding(pool: str, row: dict, expected: str | None) -> bool:
    """Match both the owner-pinned account and the implemented provider domain."""
    ref = row.get("account_ref")
    basis = IDENTITY_BASES.get(pool)
    pair = POOL_IDENTITY_EXPECTATIONS.get(pool)
    return bool(
        isinstance(expected, str) and expected and isinstance(ref, str)
        and hmac.compare_digest(ref.encode("utf-8", errors="surrogatepass"),
                                expected.encode("utf-8", errors="surrogatepass"))
        and basis and row.get("identity_basis") == basis
        and row.get("pool_id") == pool
        and pair == (row.get("provider"), row.get("client_app"))
    )


def permits_inapplicable_window(pool: str, row: dict) -> bool:
    # A verified weekly exhaustion is sufficient to deny; an absent/disabled short bucket never increases quota.
    weekly = row.get("weekly_pct")
    return bool(
        pool in ("gemini", "antigravity_claude_gpt")
        and row.get("five_hour_state") == "not_applicable" and row.get("five_hour_pct") is None
        and type(weekly) in (int, float) and weekly == 0
    )


def read_quota_center(
    path: Path,
    *,
    direct_rows: dict | None = None,
    now: datetime | None = None,
    collector_secret: bytes | None = None,
    expected_pool_accounts: dict[str, str] | None = None,
) -> dict:
    """Read and validate quota observations from disk (strictly fail-closed).

    An observation is only trusted (`status="snapshot"`) when BOTH:
    1. `source` is in `TRUSTED_COLLECTOR_SOURCES[pool]`, AND
    2. `signature` verifies against `collector_secret` (HMAC-SHA256).
    Unsigned raw JSON—even with a registered collector source string—is rejected as `unverified`.
    """
    now = datetime.now(timezone.utc) if now is None else now
    try:
        if direct_rows is not None:
            data = direct_rows.copy()
        else:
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

        if expires_dt is not None and checked_dt is not None:
            span = (expires_dt - checked_dt).total_seconds()
            if not 0 < span <= MAX_AGE_SECONDS + 1e-6:
                expires_invalid = True

        trusted_src = _trusted_source(key, row.get("source"))
        sig_valid = _verify_signature(key, row, collector_secret)

        metrics = []
        valid_fields: set[str] = set()
        for field, label, unit in fields:
            value = row.get(field)
            is_valid = checked_iso is not None and _valid_metric_value(value, unit)
            if is_valid:
                valid_fields.add(field)
            metrics.append({
                "label": label,
                "unit": unit,
                "value": value if is_valid else None,
            })

        required = REQUIRED_FIELDS.get(key, ())
        has_all_required = bool(required) and all(f in valid_fields for f in required)
        strict = expected_pool_accounts is not None
        identity_valid = not strict or matches_quota_binding(key, row, expected_pool_accounts.get(key))
        if strict and permits_inapplicable_window(key, row) and "weekly_pct" in valid_fields:
            has_all_required = True
        if (strict and key in ("gemini", "antigravity_claude_gpt") and checked_iso is not None
                and not ttl_invalid and not expires_invalid and trusted_src is not None and sig_valid
                and identity_valid
                and (expires_dt is None or now < expires_dt) and age < ttl_seconds):
            for (field, _, unit), metric in zip(fields, metrics):
                if unit == "%" and row.get(field.removesuffix("_pct") + "_state") == "not_applicable" and row.get(field) is None:
                    metric["state"] = "not_applicable"
        if strict and key in IDENTITY_BASES:
            for (field, _, unit), metric in zip(fields, metrics):
                skip_short = field == "five_hour_pct" and permits_inapplicable_window(key, row)
                if unit == "%" and not skip_short and metric.get("state") != "not_applicable":
                    name = field.removesuffix("_pct") + "_reset_at"
                    reset = _parse_iso(row.get(name))
                    if reset is not None:
                        metric["reset_at"] = reset.isoformat()
                        expires_dt = min(expires_dt, reset) if expires_dt else reset
                    else:
                        has_all_required = False
        # A balance measures units, not permission to spend. Keep the original
        # metrics for display but propagate explicit collector restrictions.
        cooldown = _parse_iso(row.get("cooldown_until"))
        if ttl_invalid or expires_invalid or ("cooldown_until" in row and cooldown is None):
            status = "invalid_ttl"
        elif not has_all_required:
            status = "unknown"
        elif trusted_src is None or not sig_valid:
            status = "unverified"
        elif not identity_valid:
            status = "unknown"
        elif (expires_dt is not None and now >= expires_dt) or (age is not None and ttl_seconds is not None and age >= ttl_seconds):
            status = "historical"
        elif row.get("error") or (key == "deepseek" and "is_available" in row and type(row["is_available"]) is not bool):
            status = "unknown"
        elif cooldown is not None and now < cooldown:
            status = "cooldown"
        elif key == "deepseek" and row.get("is_available") is False:
            status = "exhausted"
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
            "checked_at": checked_iso if has_all_required else None,
            # Includes authenticated negative/no-metric observations. A newer
            # failure must not let a delayed older positive reading refill quota.
            "attested_at": checked_iso if trusted_src is not None and sig_valid and identity_valid else None,
            "attested_scope": sign_observation("quota/identity-fence-v1", {
                "pool_id": key, "account_ref": row.get("account_ref"),
                "identity_basis": row.get("identity_basis"), "native_group_id": row.get("native_group_id"),
                "wallet_query_tag": row.get("wallet_query_tag"),
            }, collector_secret) if trusted_src is not None and sig_valid and identity_valid else None,
            "expires_at": expires_iso if has_all_required else None,
            "ttl_seconds": ttl_seconds,
            "status": status,
            "metrics": metrics,
        })
    return {"groups": groups}


def quota_admission_fence(pool: str, group: dict, checked: float) -> tuple[float | None, float, str | None]:
    """Conservative quota units, latest usable deadline and attested scope."""
    scope = group.get("attested_scope")
    if group.get("status") in ("cooldown", "exhausted"):
        return 0.0, checked, scope
    if group.get("status") != "snapshot":
        return None, checked, scope
    metrics = [m["value"] for m in group["metrics"] if m.get("value") is not None
               and (pool != "deepseek" or "余额" in m["label"])]
    if not metrics or min(metrics) <= 0:
        return 0.0, checked, scope
    expiry = checked + group["ttl_seconds"]
    if group.get("expires_at"):
        expiry = min(expiry, _parse_iso(group["expires_at"]).timestamp())
    return float(min(metrics)), expiry, scope


def increases_quota_fence(old: tuple, new: tuple, *, strict: bool) -> bool:
    """No increase in spending authority from contradictory same-stamp evidence.

    Legacy wallet-display/query fixtures have second-resolution reads and no
    attested execution identity. Preserve their refresh semantics, except an
    explicit exhaustion/cooldown cannot be changed to positive at that stamp.
    Formal admission treats ANY ambiguous increase as stale.
    """
    old_units, old_expiry, old_scope = old
    new_units, new_expiry, new_scope = new
    if new_units is None or new_units <= 0:
        return False
    if not strict:
        return old_units == 0
    return (old_units is None or old_expiry is None or new_units > old_units
            or new_expiry > old_expiry or new_scope != old_scope)


def _same_stamp_fence(pool: str, row: dict, secret: bytes, now: datetime) -> tuple:
    # Use the same parser as admission. Formal rows must carry their own
    # attested identity. The legacy compatibility path still cannot turn
    # an exhausted/cooldown observation into positive quota at that stamp.
    expected = {pool: row.get("account_ref")} if "identity_basis" in row else None
    groups = read_quota_center(Path(), direct_rows={pool: row}, now=now,
                               collector_secret=secret, expected_pool_accounts=expected)["groups"]
    group = next(g for g in groups if g["id"] == pool)
    return quota_admission_fence(pool, group, now.timestamp())
