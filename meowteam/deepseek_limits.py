"""DeepSeek official-login evidence. No credential reader, API-key lookup or client.

Signatures are domain-separated from collector snapshots. The authority key must
belong to a host that can observe AND constrain the actual billed generation.
No such production host is configured here.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from .quota_center import sign_observation

MICRO = 1_000_000
PROVIDER = "deepseek-account"
MODEL = "deepseek-v4.1-flash-1017"
SOURCE = "host:deepseek-account"
_HEX = re.compile("[0-9a-f]{64}")
_ID = re.compile("[A-Za-z0-9_.:-]{1,128}")


def account_reference(key: bytes, stable_provider_id: str) -> str:
    """Host only. Input MUST be a stable provider UID, never a login secret."""
    if not isinstance(key, bytes) or len(key) < 32 or not isinstance(stable_provider_id, str):
        raise ValueError("account identity unavailable")
    if not stable_provider_id or stable_provider_id.strip() != stable_provider_id:
        raise ValueError("account identity unavailable")
    return hmac.new(key, b"deepseek-account:uid:v1\0" + stable_provider_id.encode(), "sha256").hexdigest()


@dataclass(frozen=True)
class LaunchScope:
    task_id: str
    attempt_id: str
    dispatch_id: str
    model: str
    provider: str
    client_model: str
    binding: str  # server digest of workspace, prompt, entrypoint, effort and session


@dataclass(frozen=True)
class AccountPermit:
    scope: LaunchScope
    source: str
    account_ref: str
    login_epoch: str
    observed_at: int
    expires_at: int
    balance_micro: int
    currency: str
    rate_id: str
    task_ceiling_micro: int
    reserve_micro: int
    signature: str

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class HostEvent:
    # permit_digest binds task, attempt, dispatch, rate, cap, account and epoch.
    permit_digest: str
    reservation_id: str
    event: str
    sequence: int
    provider: str
    account_ref: str
    login_epoch: str
    observed_at: int
    balance_micro: int
    currency: str
    rate_id: str
    amount_micro: int  # conservative incremental bound, or authoritative final total
    signature: str
    request_hash: str = ""


def _amount(value) -> bool:
    return type(value) is int and 0 <= value <= 10**15


def _signed(value, key: bytes | None, domain: str) -> bool:
    if not isinstance(key, bytes) or len(key) < 32 or not isinstance(value.signature, str):
        return False
    if not _HEX.fullmatch(value.signature):
        return False
    try:
        return hmac.compare_digest(value.signature, sign_observation(domain, asdict(value), key))
    except (TypeError, ValueError, OverflowError):
        return False


def verified_grant(grant: AccountPermit, key, account, rate, now) -> bool:
    if type(grant) is not AccountPermit or type(grant.scope) is not LaunchScope:
        return False
    s = grant.scope
    return bool(
        _signed(grant, key, "deepseek/login/permit-v1")
        and grant.source == SOURCE and grant.currency == "CNY"
        and grant.account_ref == account and grant.rate_id == rate
        and all(type(x) is str and _ID.fullmatch(x)
                for x in (s.task_id, s.attempt_id, s.dispatch_id, grant.rate_id))
        and all(type(x) is str and _HEX.fullmatch(x) for x in (s.binding, grant.account_ref, grant.login_epoch))
        and (s.model, s.provider, s.client_model) == (MODEL, PROVIDER, "deepseek-flash")
        and type(grant.observed_at) is int and type(grant.expires_at) is int
        and math.isfinite(now) and grant.observed_at <= now < grant.expires_at <= grant.observed_at + 60
        and all(_amount(x) for x in (grant.balance_micro, grant.task_ceiling_micro, grant.reserve_micro))
        and 0 < grant.reserve_micro <= grant.task_ceiling_micro
    )


def verified_event(event: HostEvent, row, key, *, kind, now) -> bool:
    return bool(
        type(event) is HostEvent and _signed(event, key, "deepseek/login/event-v1")
        and event.event == kind and event.permit_digest == row["permit_digest"]
        and event.reservation_id == row["reservation_id"] and event.provider == PROVIDER
        and event.account_ref == row["account_ref"] and event.login_epoch == row["login_epoch"]
        and event.currency == "CNY" and event.rate_id == row["rate_id"]
        and type(event.sequence) is int and event.sequence == row["steps"] + (kind == "charge")
        and type(event.observed_at) is int and row["last_observed"] <= event.observed_at <= now
        and _amount(event.amount_micro) and _amount(event.balance_micro)
        and type(event.request_hash) is str and (_HEX.fullmatch(event.request_hash) if kind == "charge" else not event.request_hash)
    )


def native_observation(grant: AccountPermit) -> dict:
    # Reuse BudgetGate's single DeepSeek pool. NEVER add an API-key balance to this one.
    return dict(status="snapshot", source=grant.source, ttl_seconds=grant.expires_at-grant.observed_at,
                checked_at=datetime.fromtimestamp(grant.observed_at, timezone.utc).isoformat(),
                expires_at=datetime.fromtimestamp(grant.expires_at, timezone.utc).isoformat(),
                metrics=[{"label": "balance", "value": grant.balance_micro / MICRO}])
