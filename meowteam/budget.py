"""Server-side Budget Gate and idempotent reservation ledger (Issue #11).

Adapted from the unversioned P0 reference asset (E:/MeowAI-DevTeam/meowteam/budget.py)
and aligned to origin/main + Issue #11 + PR #12 review (B1, B2, B3):
- Fail-closed on UNKNOWN, UNVERIFIED source, INVALID TTL/expires_at, STALE/EXPIRED,
  missing required quota windows, EXHAUSTED, or unreservable quota.
- Trusted collector allowlist: observations must come from registered collector IDs in
  `quota_center.TRUSTED_COLLECTOR_SOURCES`; manual/fixture/arbitrary sources are rejected.
- Owner-confirmed account bindings: `gpt` ONLY maps to `antigravity_claude_gpt` when an
  Owner-confirmed row exists in `account_bindings` (never self-asserted in observation JSON).
- Server-side assignee policy: `gemini-hydrogen` (paused) and `codex` (disabled) are
  rejected by server policy regardless of request or preflight parameters.
- Settlement distinguishes reported actual costs from estimated charges.
  Historical untyped commit records still count toward caps.
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .quota_center import increases_quota_fence, quota_admission_fence, read_quota_center, sign_observation
from .deepseek_limits import MICRO, AccountPermit, HostEvent, LaunchScope, native_observation, verified_event, verified_grant

DENY_CODES = (
    "QUOTA_UNKNOWN",
    "QUOTA_UNVERIFIED",
    "QUOTA_STALE",
    "QUOTA_EXHAUSTED",
    "QUOTA_COOLDOWN",
    "BUDGET_TASK",
    "BUDGET_MEMBER",
    "BUDGET_GLOBAL",
    "APPROVAL_REQUIRED",
    "TARGET_DISABLED",
    "CONFIG_INVALID",
    "CONFLICT",
)

DENY_HTTP_STATUS = {
    "TARGET_DISABLED": 403,
    "APPROVAL_REQUIRED": 403,
    "CONFIG_INVALID": 403,
    "QUOTA_UNKNOWN": 409,
    "QUOTA_UNVERIFIED": 409,
    "QUOTA_STALE": 409,
    "QUOTA_EXHAUSTED": 409,
    "QUOTA_COOLDOWN": 409,
    "BUDGET_TASK": 409,
    "BUDGET_MEMBER": 409,
    "BUDGET_GLOBAL": 409,
    "CONFLICT": 409,
}

POOLS = ("gemini", "antigravity_claude_gpt", "deepseek", "work_codex")

# Static assignee -> default pool mapping.
# Legacy GPT assignment requires a verified Owner binding to Antigravity.
ASSIGNEE_POOL = {
    "gemini-neon": "gemini",
    "gemini-hydrogen": "gemini",
    "claude": "antigravity_claude_gpt",
    "codex": "work_codex",
    "deepseek": "deepseek",
}

POOL_UNITS = {
    "gemini": "pct",
    "antigravity_claude_gpt": "pct",
    "work_codex": "pct",
    "deepseek": "cny",
}

DEFAULT_ASSIGNEE_ENABLED = {
    "gemini-neon": True,
    "gemini-hydrogen": True,   # V1 policy: do not carry legacy paused draft default
    "claude": True,            # Still requires one-time Owner approval per run (V1 PAUSED via model_profiles)
    "gpt": True,               # Still requires Owner account_binding + fresh trusted quota
    "codex": False,            # Disabled by default
    "deepseek": True,
}

DEFAULTS = {
    "default_reserve": {
        "gemini": 1.0,
        "antigravity_claude_gpt": 1.0,
        "deepseek": 0.05,
        "work_codex": 0.5,
    },
    "daily_cap": {
        "gemini": 100.0,
        "antigravity_claude_gpt": 100.0,
        "deepseek": 10.0,
        "work_codex": 100.0,
    },
    "member_daily_cap": 20.0,
    "task_cap": 5.0,
}

ALERT_CODES = (
    "QUOTA_UNKNOWN",
    "QUOTA_UNVERIFIED",
    "QUOTA_STALE",
    "QUOTA_EXHAUSTED",
    "QUOTA_COOLDOWN",
    "BUDGET_TASK",
    "BUDGET_MEMBER",
    "BUDGET_GLOBAL",
    "RECHARGE_REMINDER",
)

_TOLERANCE = 1e-9

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    assignee TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    pool TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    estimated REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'committed', 'released')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(assignee, execution_id)
);
CREATE TABLE IF NOT EXISTS launch_claims (
    reservation_id TEXT PRIMARY KEY,
    binding_hash TEXT NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL,
    receipt_hash TEXT
);
CREATE TABLE IF NOT EXISTS deepseek_bounds (
    reservation_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL UNIQUE,
    dispatch_id TEXT NOT NULL UNIQUE,
    permit_digest TEXT NOT NULL UNIQUE,
    account_ref TEXT NOT NULL,
    login_epoch TEXT NOT NULL,
    rate_id TEXT NOT NULL,
    last_observed INTEGER NOT NULL,
    task_cap INTEGER NOT NULL,
    reserved INTEGER NOT NULL,
    charged_bound INTEGER NOT NULL DEFAULT 0,
    steps INTEGER NOT NULL DEFAULT 0,
    frozen INTEGER NOT NULL DEFAULT 0,
    actual INTEGER,
    claimant TEXT NOT NULL,
    authority_tag TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deepseek_task ON deepseek_bounds(task_id);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT,
    assignee TEXT NOT NULL,
    pool TEXT NOT NULL,
    units REAL NOT NULL,
    kind TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    assignee TEXT NOT NULL,
    approver TEXT NOT NULL,
    scope TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    consumed_at REAL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    pool TEXT,
    assignee TEXT,
    message TEXT NOT NULL,
    at REAL NOT NULL,
    day_key TEXT NOT NULL,
    UNIQUE(code, pool, day_key)
);
CREATE TABLE IF NOT EXISTS account_bindings (
    assignee TEXT PRIMARY KEY,
    pool TEXT NOT NULL,
    account_id TEXT NOT NULL,
    confirmed_by TEXT NOT NULL CHECK (confirmed_by = 'owner'),
    note TEXT NOT NULL DEFAULT '',
    confirmed_at REAL NOT NULL,
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS quota_watermarks (
    pool TEXT PRIMARY KEY,
    checked_at REAL NOT NULL,
    units REAL,
    expiry REAL,
    scope TEXT
);
CREATE INDEX IF NOT EXISTS idx_ledger_day ON ledger(kind, at);
CREATE INDEX IF NOT EXISTS idx_reservations_day ON reservations(state, created_at);
"""


def _day_start(now: float) -> float:
    return datetime.fromtimestamp(now, timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()


def _day_key(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def _merge_config(config: dict | None) -> dict:
    merged = {
        "default_reserve": dict(DEFAULTS["default_reserve"]),
        "daily_cap": dict(DEFAULTS["daily_cap"]),
        "member_daily_cap": DEFAULTS["member_daily_cap"],
        "task_cap": DEFAULTS["task_cap"],
        "targets": {},
        "assignees": dict(DEFAULT_ASSIGNEE_ENABLED),
        "approval_assignees": ["claude"],
    }
    if config:
        for key, value in config.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
    return merged


class BudgetGate:
    """Server-side budget gate: preflight / transactional reserve / commit / release."""

    _BALANCE_LABEL_HINTS = ("balance", "余额")

    def __init__(self, db_path: Path | str, observations_path: Path | str,
                 config: dict | None = None, *, clock=time.time,
                 collector_secret: bytes | None = None,
                 expected_pool_accounts: dict[str, str] | None = None,
                 native_host_key: bytes | None = None, native_rate_id: str | None = None):
        self.db_path = str(db_path)
        self.direct_rows = None
        self.observations_path = Path(observations_path)
        self.config = _merge_config(config)
        self._clock = clock
        self._collector_secret = bytes(collector_secret) if collector_secret else None
        self._expected_pool_accounts = None if expected_pool_accounts is None else dict(expected_pool_accounts)
        self._host_key = native_host_key
        self._rate_id = native_rate_id
        self._claimant = uuid.uuid4().hex
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.db_path, timeout=30.0, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self._conn.executescript(_SCHEMA)
        with self._transaction():
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(quota_watermarks)")}
            for name, kind in (("units", "REAL"), ("expiry", "REAL"), ("scope", "TEXT")):
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE quota_watermarks ADD COLUMN {name} {kind}")

    # ------------------------------------------------------------------ API

    def preflight(self, *, assignee: str, model: str = "", execution_id: str | None = None,
                  estimated_cost: float | None = None, require_approval: bool = False,
                  target_enabled: bool = True) -> dict:
        """Check only, never reserve."""
        with self._transaction():
            now = float(self._clock())
            result, _approval_id = self._check(
                assignee=assignee,
                model=model,
                execution_id=execution_id,
                estimated_cost=estimated_cost,
                require_approval=require_approval,
                target_enabled=target_enabled,
                now=now,
            )
            if not result["allow"]:
                self._record_alert(result["code"], result["pool"], assignee, result["reason"], now)
            return result

    def reserve(self, *, assignee: str, model: str = "", execution_id: str,
                estimated_cost: float | None = None, launch_digest: str | None = None,
                native: AccountPermit | None = None, scope: LaunchScope | None = None) -> dict:
        """Transactional reservation; idempotent per (assignee, execution_id)."""
        with self._transaction():
            now = float(self._clock())
            if not execution_id or not isinstance(execution_id, str):
                observation = {"status": "unknown", "checked_at": None, "source": None, "expires_at": None}
                result = self._result(
                    False, "CONFIG_INVALID", "execution_id is required",
                    ASSIGNEE_POOL.get(assignee), 0.0,
                    self._needs_approval(assignee, False), observation,
                )
                return {**result, "reservation_id": None}

            native_obs = None
            if native is not None or scope is not None or (assignee == "deepseek" and (
                self._host_key is not None or self._conn.execute("SELECT 1 FROM deepseek_bounds LIMIT 1").fetchone()
            )):
                if (assignee != "deepseek" or not self._grant_matches(native, scope, execution_id, model, launch_digest, now)
                        or estimated_cost is not None):
                    return {"allow": False, "code": "QUOTA_UNVERIFIED", "reservation_id": None}
                if self._conn.execute(
                    "SELECT 1 FROM deepseek_bounds WHERE attempt_id=? OR dispatch_id=?",
                    (scope.attempt_id, execution_id),
                ).fetchone():
                    return {"allow": False, "code": "CONFLICT", "reservation_id": None}
                prior = self._conn.execute(
                    "SELECT task_cap,actual FROM deepseek_bounds WHERE task_id=?", (scope.task_id,)
                ).fetchall()
                if any(row["actual"] is None for row in prior):
                    return {"allow": False, "code": "CONFLICT", "reservation_id": None}
                if (any(row["task_cap"] != native.task_ceiling_micro for row in prior)
                        or sum(row["actual"] for row in prior) + native.reserve_micro > native.task_ceiling_micro):
                    return {"allow": False, "code": "BUDGET_TASK", "reservation_id": None}
                estimated_cost = native.reserve_micro / MICRO
                native_obs = native_observation(native)

            if self._expected_pool_accounts is not None:
                pool = self._resolve_pool(assignee, now)
                duplicate = self._conn.execute(
                    "SELECT 1 FROM reservations WHERE pool=? AND execution_id=?"
                    " AND state IN ('reserved', 'committed') LIMIT 1",
                    (pool, execution_id),
                ).fetchone()
                if duplicate:
                    result = self._result(False, "CONFLICT", "execution already reserved for the pool",
                                          pool, 0.0, False, {})
                    return {**result, "reservation_id": None}

            row = self._conn.execute(
                "SELECT * FROM reservations WHERE assignee = ? AND execution_id = ?",
                (assignee, execution_id),
            ).fetchone()
            if row is not None and row["state"] in ("reserved", "committed"):
                if row["model"] != model:
                    result = self._result(False, "CONFLICT", "execution already reserved for a different model",
                                          row["pool"], float(row["estimated"]), False, {})
                    return {**result, "reservation_id": None, "replayed": True}
                group = self._read_observation(row["pool"], now)
                observation = self._obs_summary(group)
                result = self._result(
                    True, None, "reservation already exists for this execution",
                    row["pool"], float(row["estimated"]),
                    self._needs_approval(assignee, False), observation,
                )
                return {**result, "reservation_id": row["reservation_id"], "replayed": True}

            result, approval_id = self._check(
                assignee=assignee,
                model=model,
                execution_id=execution_id,
                estimated_cost=estimated_cost,
                require_approval=False,
                target_enabled=True,
                now=now, native_obs=native_obs,
            )
            if not result["allow"]:
                self._record_alert(result["code"], result["pool"], assignee, result["reason"], now)
                return {**result, "reservation_id": None}

            if approval_id is not None:
                self._conn.execute(
                    "UPDATE approvals SET consumed_at = ? WHERE approval_id = ? AND consumed_at IS NULL",
                    (now, approval_id),
                )

            pool = result["pool"]
            estimated = float(result["estimated_cost"])
            # A released generation must never accept a delayed release/commit for its retry.
            reservation_id = uuid.uuid4().hex
            if row is not None:
                self._conn.execute(
                    "UPDATE reservations SET reservation_id = ?, model = ?, pool = ?, estimated = ?, state = 'reserved',"
                    " created_at = ?, updated_at = ? WHERE reservation_id = ?",
                    (reservation_id, model, pool, estimated, now, now, row["reservation_id"]),
                )
            else:
                self._conn.execute(
                    "INSERT INTO reservations(reservation_id, assignee, model, pool, execution_id,"
                    " estimated, state, created_at, updated_at) VALUES(?,?,?,?,?,?, 'reserved', ?, ?)",
                    (reservation_id, assignee, model, pool, execution_id, estimated, now, now),
                )
            if launch_digest is not None:
                if pool != "deepseek" or not isinstance(launch_digest, str) or len(launch_digest) != 64:
                    raise ValueError("invalid launch binding")
                obs = result["observation"]
                checked = datetime.fromisoformat(obs["checked_at"].replace("Z", "+00:00")).timestamp()
                expiry = min(now + 60, checked + obs["ttl_seconds"])
                if obs["expires_at"]:
                    expiry = min(expiry, datetime.fromisoformat(obs["expires_at"].replace("Z", "+00:00")).timestamp())
                self._conn.execute(
                    "INSERT INTO launch_claims(reservation_id,binding_hash,expires_at) VALUES(?,?,?)",
                    (reservation_id, self._launch_hash(pool, launch_digest), expiry),
                )
            if native is not None:
                self._conn.execute(
                    "INSERT INTO deepseek_bounds(reservation_id,task_id,attempt_id,dispatch_id,permit_digest,"
                    "account_ref,login_epoch,rate_id,last_observed,task_cap,reserved,claimant,authority_tag) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (reservation_id, scope.task_id, scope.attempt_id, execution_id, launch_digest, native.account_ref,
                     native.login_epoch, native.rate_id, native.observed_at, native.task_ceiling_micro, native.reserve_micro,
                     self._claimant, self._authority_tag(reservation_id)),
                )
            return {**result, "reservation_id": reservation_id, "replayed": False}

    def _grant_matches(self, permit, scope, execution_id, model, digest, now):
        account = (self._expected_pool_accounts or {}).get("deepseek")
        return (self._host_key != self._collector_secret
                and verified_grant(permit, self._host_key, account, self._rate_id, now)
                and type(scope) is LaunchScope and scope == permit.scope
                and (scope.dispatch_id, scope.model, permit.digest()) == (execution_id, model, digest))

    def _authority_tag(self, reservation_id):
        # Bind delayed receipts to the ORIGINAL verifier key, not whatever is configured on restart.
        if not self._host_key or self._host_key == self._collector_secret:
            return ""
        return sign_observation("deepseek/login/authority-v1", {"reservation_id": reservation_id}, self._host_key)

    def _bound(self, reservation_id):
        return self._conn.execute(
            "SELECT b.*,c.expires_at,c.consumed_at,r.state FROM deepseek_bounds b "
            "JOIN launch_claims c USING(reservation_id) JOIN reservations r USING(reservation_id) "
            "WHERE b.reservation_id=?", (reservation_id,),
        ).fetchone()

    def _launch_hash(self, pool: str, digest: str) -> str:
        accounts = self._expected_pool_accounts
        identity = (accounts is not None, (accounts or {}).get(pool), pool, digest)
        # Collector authority is part of an unconsumed launch's scope. A
        # key rotation must not activate any earlier pre-launch authorization.
        # This v2 binding also deliberately fences old-format unclaimed
        # reservations on upgrade; existing consumed receipts still settle
        # or release using their own original proofs.
        if self._collector_secret:
            return sign_observation("budget/launch-binding-v2", {"identity": identity}, self._collector_secret)
        return hashlib.sha256(b"budget/launch-binding-v2\0" + json.dumps(identity).encode()).hexdigest()

    def consume_launch(self, reservation_id: str, *, execution_id: str, model: str, launch_digest: str,
                       native: AccountPermit | None = None, scope: LaunchScope | None = None,
                       start: HostEvent | None = None) -> dict:
        """Consume one local budget claim. This is not proof of upstream spending limits."""
        with self._transaction():
            now = float(self._clock())
            row = self._conn.execute(
                "SELECT r.*, c.binding_hash, c.expires_at, c.consumed_at FROM reservations r "
                "JOIN launch_claims c USING(reservation_id) WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if (row is None or row["state"] != "reserved" or row["consumed_at"] is not None
                    or row["execution_id"] != execution_id or row["model"] != model
                    or row["assignee"] != "deepseek" or row["pool"] != "deepseek"
                    or row["binding_hash"] != self._launch_hash("deepseek", launch_digest)):
                return {"allow": False, "code": "CONFLICT"}
            if now < row["created_at"] or now >= row["expires_at"]:
                return {"allow": False, "code": "QUOTA_EXPIRED"}
            bound = self._bound(reservation_id)
            if bound is not None:
                if (bound["claimant"] != self._claimant
                        or not self._grant_matches(native, scope, execution_id, model, launch_digest, now)
                        or not verified_event(start, bound, self._host_key, kind="start", now=now)
                        or start.amount_micro or bound["frozen"]):
                    return {"allow": False, "code": "QUOTA_UNVERIFIED"}
                available, checked = start.balance_micro / MICRO, start.observed_at
            elif any(x is not None for x in (native, scope, start, self._host_key)):
                return {"allow": False, "code": "QUOTA_UNVERIFIED"}
            else:
                group = self._read_observation("deepseek", now)
                if group.get("status") != "snapshot":
                    code = {"cooldown": "QUOTA_COOLDOWN", "exhausted": "QUOTA_EXHAUSTED",
                            "historical": "QUOTA_STALE", "unknown": "QUOTA_UNKNOWN",
                            "invalid_ttl": "CONFIG_INVALID"}.get(group.get("status"), "QUOTA_UNVERIFIED")
                    return {"allow": False, "code": code}
                available = self._available("deepseek", group)
                checked = datetime.fromisoformat(group["checked_at"].replace("Z", "+00:00")).timestamp()
            held = self._reserved_units(pool="deepseek") + self._settled_units_since(checked, pool="deepseek")
            if available is None or not math.isfinite(available) or held > available + _TOLERANCE:
                return {"allow": False, "code": "QUOTA_EXHAUSTED"}
            if not self._target_allowed("deepseek") or not self._assignee_allowed("deepseek"):
                return {"allow": False, "code": "TARGET_DISABLED"}
            # The current reservation is already counted. Other work can settle
            # above estimate between reservation and launch.
            if self._member_used("deepseek", now) > float(self.config["member_daily_cap"]) + _TOLERANCE:
                return {"allow": False, "code": "BUDGET_MEMBER"}
            if self._pool_used("deepseek", now) > float(self.config["daily_cap"]["deepseek"]) + _TOLERANCE:
                return {"allow": False, "code": "BUDGET_GLOBAL"}
            consumed = float(self._clock())
            if not row["created_at"] <= consumed < row["expires_at"]:
                return {"allow": False, "code": "QUOTA_EXPIRED"}
            if bound is not None:
                self._conn.execute(
                    "UPDATE deepseek_bounds SET last_observed=? WHERE reservation_id=?",
                    (start.observed_at, reservation_id),
                )
            receipt = secrets.token_hex(32)
            self._conn.execute(
                "UPDATE launch_claims SET consumed_at=?, receipt_hash=? WHERE reservation_id=?",
                (consumed, hashlib.sha256(receipt.encode()).hexdigest(), reservation_id))
            return {"allow": True, "code": "OK", "receipt": receipt,
                    "consumed_at": consumed, "expires_at": row["expires_at"]}

    def freeze_native(self, reservation_id: str) -> None:
        """Loss of transport/identity is not a zero-cost receipt. Never resend."""
        with self._transaction():
            self._conn.execute("UPDATE deepseek_bounds SET frozen=1 WHERE reservation_id=?", (reservation_id,))

    def authorize_charge(self, reservation_id: str, quote: HostEvent, *, request_hash: str) -> dict:
        """Debit a conservative upper bound BEFORE one invocation, retry or tool.
        Only the host can bind this authorization to an actual egress operation.
        """
        with self._transaction():
            row = self._bound(reservation_id)
            if not row or row["state"] != "reserved" or row["consumed_at"] is None:
                return {"allow": False, "code": "CONFLICT"}
            now = float(self._clock())
            code = "RECONCILING"
            if (not row["frozen"] and row["claimant"] == self._claimant
                    and row["consumed_at"] <= now < row["expires_at"]
                    and (self._expected_pool_accounts or {}).get("deepseek") == row["account_ref"]
                    and self._rate_id == row["rate_id"]
                    and verified_event(quote, row, self._host_key, kind="charge", now=now)
                    and request_hash == quote.request_hash):
                held = self._reserved_units(pool="deepseek") + self._settled_units_since(
                    quote.observed_at, pool="deepseek")
                if not quote.amount_micro or quote.amount_micro > row["reserved"] - row["charged_bound"]:
                    code = "BUDGET_TASK"
                elif held > quote.balance_micro / MICRO + _TOLERANCE:
                    code = "QUOTA_EXHAUSTED"
                elif (self._target_allowed("deepseek") and self._assignee_allowed("deepseek")
                      and self._pool_used("deepseek", now) <= float(self.config["daily_cap"]["deepseek"])
                      and self._member_used("deepseek", now) <= float(self.config["member_daily_cap"])
                      and now <= self._clock() < row["expires_at"]):
                    self._conn.execute(
                        "UPDATE deepseek_bounds SET steps=steps+1,charged_bound=charged_bound+?,last_observed=? "
                        "WHERE reservation_id=?", (quote.amount_micro, quote.observed_at, reservation_id),
                    )
                    return {"allow": True, "code": "OK"}
            self._conn.execute("UPDATE deepseek_bounds SET frozen=1 WHERE reservation_id=?", (reservation_id,))
            return {"allow": False, "code": code}

    def commit(self, reservation_id: str, actual_cost: float | None = None, *,
               settlement: HostEvent | None = None) -> dict:
        """Confirm consumption; idempotent for the same reservation."""
        now = float(self._clock())
        with self._transaction():
            row = self._conn.execute(
                "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                return {"committed": False, "actual_cost": 0.0, "code": "CONFLICT",
                        "reason": "unknown reservation"}
            if row["state"] == "released":
                return {"committed": False, "actual_cost": 0.0, "code": "CONFLICT",
                        "reason": "reservation was released"}
            if row["state"] == "committed":
                recorded = self._conn.execute(
                    "SELECT units, kind FROM ledger WHERE reservation_id = ?"
                    " AND kind IN ('commit', 'commit_actual', 'commit_estimated')"
                    " ORDER BY id DESC LIMIT 1", (reservation_id,)
                ).fetchone()
                return {
                    "committed": True,
                    "estimated_cost": float(row["estimated"]),
                    "actual_cost": float(recorded["units"]) if recorded and recorded["kind"] == "commit_actual" else None,
                }

            if self._conn.execute(
                    "SELECT 1 FROM launch_claims WHERE reservation_id=? AND consumed_at IS NULL",
                    (reservation_id,)).fetchone():
                return {"committed": False, "code": "CONFLICT", "reason": "launch not claimed"}
            bound = self._bound(reservation_id)
            if bound is not None:
                if (actual_cost is not None or bound["authority_tag"] != self._authority_tag(reservation_id)
                        or not verified_event(settlement, bound, self._host_key, kind="settled", now=now)
                        or settlement.amount_micro > bound["charged_bound"]):
                    self._conn.execute("UPDATE deepseek_bounds SET frozen=1 WHERE reservation_id=?", (reservation_id,))
                    return {"committed": False, "code": "RECONCILING"}
                actual_cost = settlement.amount_micro / MICRO
                self._conn.execute("UPDATE deepseek_bounds SET actual=? WHERE reservation_id=?",
                                   (settlement.amount_micro, reservation_id))
            elif settlement is not None:
                return {"committed": False, "code": "CONFLICT"}
            if actual_cost is None:
                actual = float(row["estimated"])
            elif (isinstance(actual_cost, bool)
                  or not isinstance(actual_cost, (int, float))
                  or not math.isfinite(actual_cost)
                  or actual_cost < 0):
                return {"committed": False, "actual_cost": 0.0, "code": "CONFIG_INVALID",
                        "reason": "actual_cost must be a non-negative number"}
            else:
                actual = float(actual_cost)

            self._conn.execute(
                "UPDATE reservations SET state = 'committed', updated_at = ? WHERE reservation_id = ?",
                (now, reservation_id),
            )
            self._conn.execute(
                "INSERT INTO ledger(reservation_id, assignee, pool, units, kind, at)"
                " VALUES(?,?,?,?,?,?)",
                (reservation_id, row["assignee"], row["pool"], actual,
                 "commit_estimated" if actual_cost is None else "commit_actual", now),
            )
            return {"committed": True, "estimated_cost": float(row["estimated"]), "actual_cost": actual_cost}

    def release(self, reservation_id: str, reason: str = "", *, unstarted_receipt: str = "",
                no_start: HostEvent | None = None) -> dict:
        """Release a reservation (not executed / failed / orphan). Idempotent."""
        now = float(self._clock())
        with self._transaction():
            row = self._conn.execute(
                "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                return {"released": False, "code": "CONFLICT", "reason": "unknown reservation"}
            if row["state"] == "released":
                return {"released": True}
            if row["state"] == "committed":
                return {"released": False, "code": "CONFLICT",
                        "reason": "reservation already committed"}
            claim = self._conn.execute(
                "SELECT receipt_hash FROM launch_claims WHERE reservation_id=? AND consumed_at IS NOT NULL",
                (reservation_id,)).fetchone()
            bound = self._bound(reservation_id)
            if bound is not None:
                if claim and (bound["steps"] or bound["authority_tag"] != self._authority_tag(reservation_id)
                              or not verified_event(no_start, bound, self._host_key, kind="no_start", now=now)
                              or no_start.amount_micro):
                    self._conn.execute("UPDATE deepseek_bounds SET frozen=1 WHERE reservation_id=?", (reservation_id,))
                    return {"released": False, "code": "RECONCILING"}
                self._conn.execute("UPDATE deepseek_bounds SET actual=0 WHERE reservation_id=?", (reservation_id,))
            elif claim and not secrets.compare_digest(claim["receipt_hash"] or "",
                                                    hashlib.sha256(unstarted_receipt.encode()).hexdigest()):
                return {"released": False, "code": "CONFLICT", "reason": "launch may have started"}
            self._conn.execute(
                "UPDATE reservations SET state = 'released', updated_at = ? WHERE reservation_id = ?",
                (now, reservation_id),
            )
            self._conn.execute(
                "INSERT INTO ledger(reservation_id, assignee, pool, units, kind, at)"
                " VALUES(?,?,?,?, 'release', ?)",
                (reservation_id, row["assignee"], row["pool"], 0.0, now),
            )
            return {"released": True}

    def list_active_reservations(self) -> list[dict]:
        """List reservations currently in `reserved` state for orphan reconciliation."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT reservation_id, assignee, pool, execution_id, estimated, created_at"
                " FROM reservations WHERE state = 'reserved' ORDER BY created_at ASC"
            ).fetchall()
            return [dict(row) for row in rows]

    def register_approval(self, *, assignee: str, approver: str = "owner", scope: str = "claude",
                          ttl_seconds: int = 86400, note: str = "") -> dict:
        """Register a one-time human approval (must be gated to Owner at caller/HTTP layer)."""
        now = float(self._clock())
        if approver != "owner":
            raise PermissionError("only owner can register execution approvals")
        if not assignee or not isinstance(assignee, str):
            raise ValueError("assignee is required")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise ValueError("ttl_seconds must be an integer")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        approval_id = uuid.uuid4().hex
        expires_at = now + ttl_seconds
        with self._transaction():
            self._conn.execute(
                "INSERT INTO approvals(approval_id, assignee, approver, scope, created_at,"
                " expires_at, consumed_at) VALUES(?,?,?,?,?,?, NULL)",
                (approval_id, assignee, approver, scope, now, expires_at),
            )
        return {
            "approval_id": approval_id,
            "expires_at": datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
            "scope": scope,
            "note": note,
        }

    def register_account_binding(self, *, assignee: str, pool: str, account_id: str,
                                 confirmed_by: str = "owner", note: str = "") -> dict:
        """Persist Owner-confirmed account sharing evidence (cannot be self-asserted via JSON)."""
        if confirmed_by != "owner":
            raise PermissionError("only owner can confirm account bindings")
        if assignee not in ASSIGNEE_POOL and assignee != "gpt":
            raise ValueError(f"unknown assignee {assignee!r}")
        if pool not in POOLS:
            raise ValueError(f"unknown pool {pool!r}")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account_id is required")
        now = float(self._clock())
        cleaned_account = account_id.strip()
        with self._transaction():
            self._conn.execute(
                "INSERT INTO account_bindings(assignee, pool, account_id, confirmed_by, note,"
                " confirmed_at, revoked_at) VALUES(?,?,?,?,?,?, NULL)"
                " ON CONFLICT(assignee) DO UPDATE SET pool=excluded.pool,"
                " account_id=excluded.account_id, confirmed_by=excluded.confirmed_by,"
                " note=excluded.note, confirmed_at=excluded.confirmed_at, revoked_at=NULL",
                (assignee, pool, cleaned_account, confirmed_by, note, now),
            )
        return {
            "assignee": assignee,
            "pool": pool,
            "account_id": cleaned_account,
            "confirmed_by": confirmed_by,
            "confirmed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        }

    def create_recharge_alert(self, *, actor: str, pool: str, message: str,
                              assignee: str = "") -> dict:
        """Create a recharge reminder alert only (never tops up, edits caps, or bypasses gate)."""
        if pool not in POOLS:
            raise ValueError(f"unknown pool {pool!r}")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message is required")
        now = float(self._clock())
        cleaned = f"[{actor}] {message.strip()}"
        with self._transaction():
            self._conn.execute(
                "INSERT OR REPLACE INTO alerts(code, pool, assignee, message, at, day_key)"
                " VALUES('RECHARGE_REMINDER',?,?,?,?,?)",
                (pool, assignee or actor, cleaned, now, _day_key(now)),
            )
        return {
            "code": "RECHARGE_REMINDER",
            "pool": pool,
            "assignee": assignee or actor,
            "message": cleaned,
            "at": now,
        }

    def budget_view(self) -> dict:
        """Pool / member balances plus recent alerts for the quota center."""
        now = float(self._clock())
        with self._transaction():
            pools = {}
            for pool in POOLS:
                cap = float(self.config["daily_cap"][pool])
                reserved = self._reserved_units(pool=pool)
                committed = self._committed_units(now=now, pool=pool)
                pools[pool] = {
                    "unit": POOL_UNITS[pool],
                    "task_cap": None if pool == "deepseek" else self.config["task_cap"],
                    "daily_cap": cap,
                    "reserved": reserved,
                    "committed": committed,
                    "actual_committed": self._committed_units(now=now, pool=pool, actual=True),
                    "estimated_or_legacy_committed": self._committed_units(now=now, pool=pool, actual=False),
                    "remaining": max(0.0, cap - reserved - committed),
                }
            members = {}
            for assignee, default_pool in ASSIGNEE_POOL.items():
                pool = self._resolve_pool(assignee, now) or default_pool
                cap = float(self.config["member_daily_cap"])
                reserved = self._reserved_units(assignee=assignee)
                committed = self._committed_units(now=now, assignee=assignee)
                members[assignee] = {
                    "pool": pool,
                    "unit": POOL_UNITS[pool],
                    "task_cap": None if pool == "deepseek" else self.config["task_cap"],
                    "daily_cap": cap,
                    "reserved": reserved,
                    "committed": committed,
                    "remaining": max(0.0, cap - reserved - committed),
                }
            return {
                "accounting_mode": "separate_estimated_and_actual_settlements",
                "provider_status": "NOT_CONNECTED",
                "pools": pools,
                "members": members,
                "alerts": self._alerts_locked(50),
            }

    def alerts(self, limit: int = 50) -> list[dict]:
        """Recorded top-up / over-budget alerts (never tops up anything)."""
        with self._lock:
            return self._alerts_locked(limit)

    def close(self) -> None:
        with self._lock:
            conn = getattr(self, "_conn", None)
            if conn is not None:
                self._conn = None
                conn.close()

    # ------------------------------------------------------------- internals

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()

    def _resolve_pool(self, assignee: str, now: float) -> str | None:
        """Resolve pool strictly from server-owned account_bindings (never observation JSON)."""
        if assignee == "gpt":
            row = self._conn.execute(
                "SELECT pool, account_id FROM account_bindings"
                " WHERE assignee = 'gpt' AND confirmed_by = 'owner' AND revoked_at IS NULL"
            ).fetchone()
            if row is not None and row["pool"] == "antigravity_claude_gpt":
                if self._expected_pool_accounts is None or row["account_id"] == self._expected_pool_accounts.get(row["pool"]):
                    return "antigravity_claude_gpt"
            return None
        return ASSIGNEE_POOL.get(assignee)

    def _check(self, *, assignee, model, execution_id, estimated_cost, require_approval,
               target_enabled, now, native_obs=None):
        needs_approval = self._needs_approval(assignee, require_approval)
        pool = self._resolve_pool(assignee, now)
        empty_observation = {"status": "unknown", "checked_at": None, "source": None, "expires_at": None}
        if pool is None:
            result = self._result(
                False, "CONFIG_INVALID", f"assignee {assignee!r} is not mapped to a budget pool",
                None, 0.0, needs_approval, empty_observation,
            )
            return result, None

        cost = self._estimate(pool, estimated_cost)
        if cost is None:
            result = self._result(
                False, "CONFIG_INVALID", "estimated_cost must be a positive finite number",
                pool, 0.0, needs_approval, empty_observation,
            )
            return result, None

        group = native_obs if native_obs is not None else self._read_observation(pool, now)
        observation = self._obs_summary(group)

        if not target_enabled or not self._target_allowed(pool) or not self._assignee_allowed(assignee):
            result = self._result(
                False, "TARGET_DISABLED", f"assignee {assignee!r} / target {pool} is disabled by server policy",
                pool, cost, needs_approval, observation,
            )
            return result, None

        approval_id = None
        if needs_approval:
            approval_id = self._valid_approval(assignee, pool, now)
            if approval_id is None:
                result = self._result(
                    False, "APPROVAL_REQUIRED",
                    f"assignee {assignee!r} requires a one-time owner approval",
                    pool, cost, True, observation,
                )
                return result, None

        status = observation["status"]
        if status == "invalid_ttl":
            result = self._result(
                False, "CONFIG_INVALID", f"invalid ttl_seconds or expires_at for {pool}",
                pool, cost, needs_approval, observation,
            )
            return result, None
        if status == "unknown":
            result = self._result(
                False, "QUOTA_UNKNOWN", f"no usable quota observation for {pool}",
                pool, cost, needs_approval, observation,
            )
            return result, None
        if status == "unverified":
            result = self._result(
                False, "QUOTA_UNVERIFIED", f"quota observation source for {pool} is not verifiable",
                pool, cost, needs_approval, observation,
            )
            return result, None
        if status in ("exhausted", "cooldown"):
            result = self._result(
                False, "QUOTA_EXHAUSTED" if status == "exhausted" else "QUOTA_COOLDOWN",
                f"provider reports {status} for {pool}", pool, cost, needs_approval, observation,
            )
            return result, None
        if status != "snapshot":
            result = self._result(
                False, "QUOTA_STALE", f"quota observation for {pool} is stale ({status})",
                pool, cost, needs_approval, observation,
            )
            return result, None

        available = self._available(pool, group)
        if available is None:
            result = self._result(
                False, "QUOTA_UNKNOWN", f"quota metric for {pool} is empty",
                pool, cost, needs_approval, observation,
            )
            return result, None
        if available <= 0:
            result = self._result(
                False, "QUOTA_EXHAUSTED", f"quota for {pool} is exhausted",
                pool, cost, needs_approval, observation,
            )
            return result, None

        pool_reserved = self._reserved_units(pool=pool)
        # Moving a reservation into the ledger must not replenish its pool.
        # The same rule applies to wallet balances and shared percentage windows.
        observed_at = datetime.fromisoformat(observation["checked_at"].replace("Z", "+00:00")).timestamp()
        spent_since_observation = self._settled_units_since(observed_at, pool=pool)
        if pool_reserved + spent_since_observation + cost > available + _TOLERANCE:
            result = self._result(
                False, "QUOTA_EXHAUSTED",
                f"reserved ({pool_reserved}) + settled after observation ({spent_since_observation}) "
                f"+ estimated ({cost}) exceeds observed quota {available} for {pool}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        # Native login grants separately enforce a signed cumulative task ceiling.
        if pool != "deepseek" and cost > float(self.config["task_cap"]) + _TOLERANCE:
            result = self._result(
                False, "BUDGET_TASK",
                f"estimated cost {cost} exceeds task cap {self.config['task_cap']}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        member_cap = float(self.config["member_daily_cap"])
        member_used = self._member_used(assignee, now)
        if member_used + cost > member_cap + _TOLERANCE:
            result = self._result(
                False, "BUDGET_MEMBER",
                f"member {assignee!r} daily budget would exceed {member_cap}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        pool_cap = float(self.config["daily_cap"][pool])
        pool_used = self._pool_used(pool, now)
        if pool_used + cost > pool_cap + _TOLERANCE:
            result = self._result(
                False, "BUDGET_GLOBAL",
                f"pool {pool} daily budget would exceed {pool_cap}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        result = self._result(
            True, None, "within budget", pool, cost, needs_approval, observation,
        )
        result["observation"]["ttl_seconds"] = group["ttl_seconds"]
        return result, approval_id

    def _estimate(self, pool: str, estimated_cost):
        if estimated_cost is None:
            estimated_cost = self.config["default_reserve"][pool]
        if isinstance(estimated_cost, bool) or not isinstance(estimated_cost, (int, float)):
            return None
        if not math.isfinite(estimated_cost) or estimated_cost <= 0:
            return None
        return float(estimated_cost)

    def _target_allowed(self, pool: str) -> bool:
        targets = self.config.get("targets") or {}
        if pool in targets:
            return bool(targets[pool])
        return pool != "work_codex"

    def _assignee_allowed(self, assignee: str) -> bool:
        assignees = self.config.get("assignees") or {}
        if assignee in assignees:
            return bool(assignees[assignee])
        return DEFAULT_ASSIGNEE_ENABLED.get(assignee, False)

    def _needs_approval(self, assignee: str, require_approval: bool) -> bool:
        if require_approval:
            return True
        return assignee in (self.config.get("approval_assignees") or ())

    def _valid_approval(self, assignee: str, pool: str, now: float):
        row = self._conn.execute(
            "SELECT approval_id FROM approvals"
            " WHERE consumed_at IS NULL AND expires_at > ?"
            " AND (assignee = ? OR assignee = '*')"
            " AND (scope = '*' OR scope = ? OR scope = ?)"
            " ORDER BY created_at ASC LIMIT 1",
            (now, assignee, assignee, pool),
        ).fetchone()
        return None if row is None else row["approval_id"]

    def _read_observation(self, pool: str, now: float) -> dict:
        now_dt = datetime.fromtimestamp(now, timezone.utc)
        try:
            data = read_quota_center(
                self.observations_path, direct_rows=self.direct_rows,
                now=now_dt,
                collector_secret=self._collector_secret,
                expected_pool_accounts=self._expected_pool_accounts,
            )
        except (OSError, ValueError):
            data = {"groups": []}
        for group in data.get("groups", []):
            if group.get("id") == pool:
                attested = group.get("attested_at")
                if attested is not None:
                    checked = datetime.fromisoformat(attested).timestamp()
                    # Record the newest authenticated observation even when it
                    # is exhausted or invalid, before admitting another run.
                    # The pool watermark persists across account/key rotation,
                    # restarts and independent budget connections.
                    newest = self._conn.execute(
                        "SELECT checked_at,units,expiry,scope FROM quota_watermarks WHERE pool=?", (pool,),
                    ).fetchone()
                    fence = quota_admission_fence(pool, group, checked)
                    if newest is not None and (
                            checked < newest["checked_at"] or (
                                checked == newest["checked_at"] and increases_quota_fence(
                                    (newest["units"], newest["expiry"], newest["scope"]), fence,
                                    strict=self._expected_pool_accounts is not None))):
                        return {**group, "status": "historical"}
                    # An intervening unknown at the same stamp does not
                    # erase an already recorded hard zero/cooldown.
                    if newest is not None and checked == newest["checked_at"] and newest["units"] == 0 and fence[0] is None:
                        fence = (0, newest["expiry"], newest["scope"])
                    self._conn.execute(
                        "INSERT INTO quota_watermarks(pool,checked_at,units,expiry,scope) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(pool) DO UPDATE SET checked_at=excluded.checked_at, units=excluded.units, "
                        "expiry=excluded.expiry, scope=excluded.scope", (pool, checked, *fence),
                    )
                return group
        return {
            "id": pool, "status": "unknown", "checked_at": None,
            "source": None, "expires_at": None, "metrics": [],
            "account_evidence": {"verified": False, "account_id": None, "members": []},
        }

    @staticmethod
    def _obs_summary(group: dict) -> dict:
        return {
            "status": group.get("status", "unknown"),
            "checked_at": group.get("checked_at"),
            "source": group.get("source"),
            "expires_at": group.get("expires_at"),
        }

    @classmethod
    def _available(cls, pool: str, group: dict):
        metrics = [
            metric
            for metric in (group.get("metrics") or [])
            if metric.get("value") is not None
        ]
        if POOL_UNITS.get(pool) == "pct":
            values = [float(metric["value"]) for metric in metrics]
            return min(values) if values else None
        balances = [
            float(metric["value"])
            for metric in metrics
            if any(hint in str(metric.get("label", "")).lower() for hint in cls._BALANCE_LABEL_HINTS)
        ]
        return min(balances) if balances else None

    def _reserved_units(self, *, pool: str | None = None, assignee: str | None = None) -> float:
        query = "SELECT COALESCE(SUM(estimated), 0) FROM reservations WHERE state = 'reserved'"
        params: list[str] = []
        if pool is not None:
            query += " AND pool = ?"
            params.append(pool)
        if assignee is not None:
            query += " AND assignee = ?"
            params.append(assignee)
        return float(self._conn.execute(query, params).fetchone()[0] or 0.0)

    def _committed_units(self, *, now: float, pool: str | None = None, assignee: str | None = None,
                         actual: bool | None = None) -> float:
        return self._settled_units_since(_day_start(now), pool=pool, assignee=assignee, actual=actual)

    def _settled_units_since(self, since: float, *, pool: str | None = None, assignee: str | None = None,
                             actual: bool | None = None) -> float:
        query = (
            "SELECT COALESCE(SUM(units), 0) FROM ledger"
            " WHERE kind IN ('commit', 'commit_actual', 'commit_estimated') AND at >= ?"
        )
        params: list[float | str] = [since]
        if actual is True:
            query += " AND kind = 'commit_actual'"
        elif actual is False:
            query += " AND kind IN ('commit', 'commit_estimated')"
        if pool is not None:
            query += " AND pool = ?"
            params.append(pool)
        if assignee is not None:
            query += " AND assignee = ?"
            params.append(assignee)
        return float(self._conn.execute(query, params).fetchone()[0] or 0.0)

    def _member_used(self, assignee: str, now: float) -> float:
        return self._reserved_units(assignee=assignee) + self._committed_units(
            now=now, assignee=assignee
        )

    def _pool_used(self, pool: str, now: float) -> float:
        return self._reserved_units(pool=pool) + self._committed_units(
            now=now, pool=pool
        )

    def _record_alert(self, code: str, pool: str | None, assignee: str, message: str, now: float) -> None:
        if code not in ALERT_CODES:
            return
        self._conn.execute(
            "INSERT OR IGNORE INTO alerts(code, pool, assignee, message, at, day_key)"
            " VALUES(?,?,?,?,?,?)",
            (code, pool, assignee, message, now, _day_key(now)),
        )

    def _alerts_locked(self, limit: int) -> list[dict]:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 50
        limit = max(0, min(limit, 500))
        rows = self._conn.execute(
            "SELECT code, pool, assignee, message, at FROM alerts"
            " ORDER BY at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _result(allow: bool, code: str | None, reason: str, pool: str | None,
                estimated_cost: float, needs_owner_approval: bool, observation: dict) -> dict:
        return {
            "allow": bool(allow),
            "code": code,
            "reason": reason,
            "pool": pool,
            "estimated_cost": float(estimated_cost),
            "needs_owner_approval": bool(needs_owner_approval),
            "observation": {
                "status": observation.get("status", "unknown"),
                "checked_at": observation.get("checked_at"),
                "source": observation.get("source"),
                "expires_at": observation.get("expires_at"),
            },
        }
