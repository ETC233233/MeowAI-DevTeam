"""Native Antigravity quota collection with provider-derived account binding."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess

from ..quota_center import _parse_iso, permits_inapplicable_window, update_signed_pool_observations
from .quota_collector import GEMINI_COLLECTOR_SOURCE, GEMINI_EXPECTED_CLIENT_APP, GEMINI_EXPECTED_PROVIDER

POOLS = ("gemini", "antigravity_claude_gpt")
WINDOWS = {
    "5h": "five_hour", "five hour": "five_hour", "5 hour": "five_hour", "5 hours": "five_hour",
    "weekly": "weekly", "1w": "weekly", "1 week": "weekly", "7d": "weekly",
}
LOCAL_ERRORS = frozenset((
    "desktop_missing_or_ambiguous", "server_missing_or_ambiguous", "hub_missing_or_ambiguous", "invalid_hub",
    "unsafe_path", "unsafe_hub", "untrusted_hub_owner", "untrusted_hub_access", "untrusted_binary",
    "untrusted_listener", "server_replaced", "quota_request_failed", "local_quota_unavailable",
    "process_identity_unavailable",
))


class AntigravityQuotaUnavailable(ValueError):
    pass


def read_native_quota(*, display_only=False) -> dict:
    if os.name != "nt":
        raise AntigravityQuotaUnavailable("windows_native_client_required")
    script = Path(__file__).resolve().parents[2] / "scripts" / "read_antigravity_quota.ps1"
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    if display_only:
        import shutil
        # Use only a machine-installed shell, never a workspace executable.
        root = Path(os.environ["ProgramFiles"])
        installed = root / "PowerShell/7/pwsh.exe"
        detected = shutil.which("pwsh.exe")
        if installed.is_file():
            shell = installed
        elif detected and Path(detected).resolve().is_relative_to((root / "WindowsApps").resolve()):
            shell = Path(detected).resolve()
    try:
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-File", str(script)] + (["-DisplayOnly"] if display_only else []),
            check=False, timeout=20, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env={key: value for key, value in os.environ.items()
                 if not key.upper().startswith(("MEOW_", "MEOWTEAM_")) and key.upper() != "DEEPSEEK_API_KEY"},
        )
        diagnostic = result.stderr.replace(b"\0", b"").lower()
        policy_blocked = (
            b"pssecurityexception" in diagnostic or b"running scripts is disabled" in diagnostic
            or (b"unauthorizedaccess" in diagnostic and b"execution_policies" in diagnostic)
        )
        if result.returncode and policy_blocked:
            raise AntigravityQuotaUnavailable("local_script_policy_blocked")
        data = json.loads(result.stdout)
    except AntigravityQuotaUnavailable:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AntigravityQuotaUnavailable("local_quota_unavailable") from None
    if result.returncode or not isinstance(data, dict):
        reason = data.get("error") if isinstance(data, dict) else None
        raise AntigravityQuotaUnavailable(reason if isinstance(reason, str) and reason in LOCAL_ERRORS
                                          else "local_quota_unavailable")
    return data


def _provider_account_ref(response: dict, secret: bytes) -> str:
    # Process owner and configured labels do not attest vendor account ownership.
    native_id = response.get("accountId")
    if not isinstance(native_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", native_id):
        raise AntigravityQuotaUnavailable("provider_account_not_observed")
    value = ("antigravity-native-account:" + native_id).encode("utf-8")
    return "antigravity:" + hmac.new(secret, value, hashlib.sha256).hexdigest()


def _normalize_group(group: dict, observed_at: datetime) -> dict:
    values: dict = {}
    seen = set()
    expires = observed_at + timedelta(seconds=120)
    buckets = group.get("buckets")
    if not isinstance(buckets, list):
        raise AntigravityQuotaUnavailable("quota_windows_missing")
    for bucket in buckets:
        if not isinstance(bucket, dict) or not isinstance(bucket.get("window"), str):
            continue
        field = WINDOWS.get(bucket["window"].strip().casefold())
        if field is None:
            continue
        if field in seen:
            raise AntigravityQuotaUnavailable("ambiguous_quota_windows")
        seen.add(field)
        fraction = bucket.get("remainingFraction")
        if bucket.get("applicable") is False and fraction is None:
            values[field + "_state"] = "not_applicable"
            continue
        if bucket.get("applicable") is False or type(fraction) not in (float, int) or not 0 <= fraction <= 1:
            raise AntigravityQuotaUnavailable("invalid_quota_fraction")
        reset = _parse_iso(bucket.get("resetTime"))
        if reset is None or reset <= observed_at:
            raise AntigravityQuotaUnavailable("missing_or_expired_quota_reset")
        values[field + "_pct"] = fraction * 100
        values[field + "_reset_at"] = reset.isoformat()
        expires = min(expires, reset)
    if seen != {"five_hour", "weekly"}:
        raise AntigravityQuotaUnavailable("quota_windows_missing")
    return {**values, "expires_at": expires.isoformat()}


def collect_antigravity_observations(
    path: Path, *, secret: bytes, expected_accounts: dict[str, str], group_ids: dict[str, str],
    read=read_native_quota, clock=None,
) -> dict[str, str]:
    """Publish both slots atomically. A failed read replaces the previous rows."""
    observed_at = clock() if clock else datetime.now(timezone.utc)
    rows = {
        pool: {"pool_id": pool, "source": GEMINI_COLLECTOR_SOURCE, "checked_at": observed_at.isoformat()}
        for pool in POOLS
    }
    status = {}
    try:
        requested = [group_ids[pool] for pool in POOLS if group_ids.get(pool)]
        if len(requested) != len(set(requested)):
            raise AntigravityQuotaUnavailable("duplicate_group_binding")
        if not any(group_ids.get(pool) and expected_accounts.get(pool) for pool in POOLS):
            raise AntigravityQuotaUnavailable("account_or_group_binding_missing")
        payload = read()
        if not isinstance(payload, dict) or not isinstance(payload.get("groups"), list):
            raise AntigravityQuotaUnavailable("invalid_native_quota")
        account_ref = _provider_account_ref(payload, secret)
        for pool in POOLS:
            try:
                expected = expected_accounts.get(pool, "")
                group_id = group_ids.get(pool)
                if not expected or not group_id or not hmac.compare_digest(expected.encode("utf-8"), account_ref.encode("utf-8")):
                    raise AntigravityQuotaUnavailable("account_or_group_binding_mismatch")
                matches = [group for group in payload["groups"] if isinstance(group, dict) and group.get("id") == group_id]
                if len(matches) != 1:
                    raise AntigravityQuotaUnavailable("native_group_missing_or_ambiguous")
                rows[pool].update(_normalize_group(matches[0], observed_at))
                rows[pool].update(provider=GEMINI_EXPECTED_PROVIDER, client_app=GEMINI_EXPECTED_CLIENT_APP,
                                  account_ref=account_ref, native_group_id=group_id,
                                  identity_basis="antigravity_local_account", ttl_seconds=120)
                complete = "five_hour_pct" in rows[pool] and "weekly_pct" in rows[pool]
                if complete or permits_inapplicable_window(pool, rows[pool]):
                    status[pool] = "snapshot"
                else:
                    status[pool] = "window_not_applicable"
            except AntigravityQuotaUnavailable as exc:
                status[pool] = str(exc)
                rows[pool]["error"] = status[pool]
    except AntigravityQuotaUnavailable as exc:
        for pool in POOLS:
            status[pool] = str(exc)
            rows[pool]["error"] = status[pool]
    update_signed_pool_observations(path, rows, secret)
    return status
