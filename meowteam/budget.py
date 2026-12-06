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
- Accounting note: `committed` currently records **estimated reservation units** because
  `Store.complete()` does not receive real provider token/currency usage and real
  providers remain `NOT_CONNECTED`.
"""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .quota_center import read_quota_center

DENY_CODES = (
    "QUOTA_UNKNOWN",
    "QUOTA_UNVERIFIED",
    "QUOTA_STALE",
    "QUOTA_EXHAUSTED",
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
    "BUDGET_TASK": 409,
    "BUDGET_MEMBER": 409,
    "BUDGET_GLOBAL": 409,
    "CONFLICT": 409,
}

POOLS = ("gemini", "antigravity_claude_gpt", "deepseek", "work_codex", "dot")

# Static assignee -> default pool mapping.
# Note: `gpt` is intentionally mapped to `dot` (no assumed sharing with Claude) unless
# verified account_evidence explicitly confirms `gpt` shares `antigravity_claude_gpt`.
ASSIGNEE_POOL = {
    "gemini-neon": "gemini",
    "gemini-hydrogen": "gemini",
    "claude": "antigravity_claude_gpt",
    "gpt": "dot",
    "codex": "work_codex",
    "deepseek": "deepseek",
}

POOL_UNITS = {
    "gemini": "pct",
    "antigravity_claude_gpt": "pct",
    "work_codex": "pct",
    "deepseek": "cny",
    "dot": "unknown",
}

DEFAULT_ASSIGNEE_ENABLED = {
    "gemini-neon": True,
    "gemini-hydrogen": False,  # Hydrogen paused by server-side policy
    "claude": True,            # Still requires one-time Owner approval per run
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
        "dot": 1.0,
    },
    "daily_cap": {
        "gemini": 100.0,
        "antigravity_claude_gpt": 100.0,
        "deepseek": 10.0,
        "work_codex": 100.0,
        "dot": 0.0,
    },
    "member_daily_cap": 20.0,
    "task_cap": 5.0,
}

ALERT_CODES = (
    "QUOTA_UNKNOWN",
    "QUOTA_UNVERIFIED",
    "QUOTA_STALE",
    "QUOTA_EXHAUSTED",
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
CREATE INDEX IF NOT EXISTS idx_ledger_day ON ledger(kind, at);
CREATE INDEX IF NOT EXISTS idx_reservations_day ON reservations(state, created_at);
"""


def _day_start(now: float) -> float:
    return datetime.fromtimestamp(now, timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()


def _day_key(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def _to_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _merge_config(config: dict | None) -> dict:
    merged = {
        "default_reserve": dict(DEFAULTS["default_reserve"]),
        "daily_cap": dict(DEFAULTS["daily_cap"]),
        "member_daily_cap": DEFAULTS["member_daily_cap"],
        "task_cap": DEFAULTS["task_cap"],
        "deepseek_currency": "CNY",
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
                 collector_secret: bytes | None = None):
        self.db_path = str(db_path)
        self.observations_path = Path(observations_path)
        self.config = _merge_config(config)
        self._clock = clock
        self._collector_secret = bytes(collector_secret) if collector_secret else None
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

    # ------------------------------------------------------------------ API

    def preflight(self, *, assignee: str, model: str = "", execution_id: str | None = None,
                  estimated_cost: float | None = None, require_approval: bool = False,
                  target_enabled: bool = True) -> dict:
        """Check only, never reserve."""
        now = float(self._clock())
        with self._transaction():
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
                estimated_cost: float | None = None) -> dict:
        """Transactional reservation; idempotent per (assignee, execution_id)."""
        now = float(self._clock())
        with self._transaction():
            if not execution_id or not isinstance(execution_id, str):
                observation = {"status": "unknown", "checked_at": None, "source": None, "expires_at": None}
                result = self._result(
                    False, "CONFIG_INVALID", "execution_id is required",
                    ASSIGNEE_POOL.get(assignee), 0.0,
                    self._needs_approval(assignee, False), observation,
                )
                return {**result, "reservation_id": None}

            row = self._conn.execute(
                "SELECT * FROM reservations WHERE assignee = ? AND execution_id = ?",
                (assignee, execution_id),
            ).fetchone()
            if row is not None and row["state"] in ("reserved", "committed"):
                group = self._read_observation(row["pool"], now)
                observation = self._obs_summary(group)
                result = self._result(
                    True, None, "reservation already exists for this execution",
                    row["pool"], float(row["estimated"]),
                    self._needs_approval(assignee, False), observation,
                )
                return {**result, "reservation_id": row["reservation_id"]}

            result, approval_id = self._check(
                assignee=assignee,
                model=model,
                execution_id=execution_id,
                estimated_cost=estimated_cost,
                require_approval=False,
                target_enabled=True,
                now=now,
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
            if row is not None:
                reservation_id = row["reservation_id"]
                self._conn.execute(
                    "UPDATE reservations SET model = ?, pool = ?, estimated = ?, state = 'reserved',"
                    " created_at = ?, updated_at = ? WHERE reservation_id = ?",
                    (model, pool, estimated, now, now, reservation_id),
                )
            else:
                reservation_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO reservations(reservation_id, assignee, model, pool, execution_id,"
                    " estimated, state, created_at, updated_at) VALUES(?,?,?,?,?,?, 'reserved', ?, ?)",
                    (reservation_id, assignee, model, pool, execution_id, estimated, now, now),
                )
            return {**result, "reservation_id": reservation_id}

    def commit(self, reservation_id: str, actual_cost: float | None = None) -> dict:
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
                    "SELECT units FROM ledger WHERE reservation_id = ? AND kind = 'commit'"
                    " ORDER BY id DESC LIMIT 1", (reservation_id,)
                ).fetchone()
                actual = float(recorded["units"]) if recorded is not None else float(row["estimated"])
                return {"committed": True, "actual_cost": actual}

            if actual_cost is None:
                actual = float(row["estimated"])
            elif (isinstance(actual_cost, bool)
                  or not isinstance(actual_cost, (int, float))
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
                " VALUES(?,?,?,?, 'commit', ?)",
                (reservation_id, row["assignee"], row["pool"], actual, now),
            )
            return {"committed": True, "actual_cost": actual}

    def release(self, reservation_id: str, reason: str = "") -> dict:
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
        if assignee not in ASSIGNEE_POOL:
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
                reserved = self._reserved_units(now=now, pool=pool)
                committed = self._committed_units(now=now, pool=pool)
                pools[pool] = {
                    "unit": POOL_UNITS[pool],
                    "daily_cap": cap,
                    "reserved": reserved,
                    "committed": committed,
                    "remaining": max(0.0, cap - reserved - committed),
                }
            members = {}
            for assignee, default_pool in ASSIGNEE_POOL.items():
                pool = self._resolve_pool(assignee, now) or default_pool
                cap = float(self.config["member_daily_cap"])
                reserved = self._reserved_units(now=now, assignee=assignee)
                committed = self._committed_units(now=now, assignee=assignee)
                members[assignee] = {
                    "pool": pool,
                    "unit": POOL_UNITS[pool],
                    "daily_cap": cap,
                    "reserved": reserved,
                    "committed": committed,
                    "remaining": max(0.0, cap - reserved - committed),
                }
            return {
                "accounting_mode": "estimated_reservation_units",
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
                "SELECT pool FROM account_bindings"
                " WHERE assignee = 'gpt' AND confirmed_by = 'owner' AND revoked_at IS NULL"
            ).fetchone()
            if row is not None and row["pool"] == "antigravity_claude_gpt":
                return "antigravity_claude_gpt"
            return "dot"
        return ASSIGNEE_POOL.get(assignee)

    def _check(self, *, assignee, model, execution_id, estimated_cost, require_approval,
               target_enabled, now):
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
                False, "CONFIG_INVALID", "estimated_cost must be a non-negative number",
                pool, 0.0, needs_approval, empty_observation,
            )
            return result, None

        group = self._read_observation(pool, now)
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
        if status == "exhausted" or group.get("is_available") is False:
            result = self._result(
                False, "QUOTA_EXHAUSTED", f"quota for {pool} reports unavailable/exhausted",
                pool, cost, needs_approval, observation,
            )
            return result, None
        if status != "snapshot":
            result = self._result(
                False, "QUOTA_STALE", f"quota observation for {pool} is stale ({status})",
                pool, cost, needs_approval, observation,
            )
            return result, None

        if group.get("connection_status") == "NOT_CONNECTED":
            result = self._result(
                False, "QUOTA_UNVERIFIED",
                f"{pool} collector account does not match agent account (NOT_CONNECTED)",
                pool, cost, needs_approval, observation,
            )
            return result, None

        target_currency = str(self.config.get("deepseek_currency", "CNY")).upper() if pool == "deepseek" else None
        if pool == "deepseek" and group.get("currency") and group.get("currency") != target_currency:
            result = self._result(
                False, "QUOTA_UNKNOWN",
                f"deepseek observation currency {group.get('currency')!r} does not match target {target_currency!r}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        available = self._available(pool, group, target_currency=target_currency)
        if available is None:
            result = self._result(
                False, "QUOTA_UNKNOWN", f"quota metric for {pool} is empty",
                pool, cost, needs_approval, observation,
            )
            return result, None
        cost_dec = _to_decimal(cost)
        if available <= Decimal("0"):
            result = self._result(
                False, "QUOTA_EXHAUSTED", f"quota for {pool} is exhausted",
                pool, cost, needs_approval, observation,
            )
            return result, None

        pool_reserved = self._reserved_decimal(now=now, pool=pool)
        if pool_reserved + cost_dec > available:
            result = self._result(
                False, "QUOTA_EXHAUSTED",
                f"reserved ({pool_reserved}) + estimated ({cost_dec}) exceeds remaining quota {available} for {pool}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        task_cap_dec = _to_decimal(self.config["task_cap"])
        if cost_dec > task_cap_dec:
            result = self._result(
                False, "BUDGET_TASK",
                f"estimated cost {cost_dec} exceeds task cap {task_cap_dec}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        member_cap = _to_decimal(self.config["member_daily_cap"])
        member_used = self._member_used_decimal(assignee, now)
        if member_used + cost_dec > member_cap:
            result = self._result(
                False, "BUDGET_MEMBER",
                f"member {assignee!r} daily budget would exceed {member_cap}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        pool_cap = _to_decimal(self.config["daily_cap"][pool])
        pool_used = self._pool_used_decimal(pool, now)
        if pool_used + cost_dec > pool_cap:
            result = self._result(
                False, "BUDGET_GLOBAL",
                f"pool {pool} daily budget would exceed {pool_cap}",
                pool, cost, needs_approval, observation,
            )
            return result, None

        result = self._result(
            True, None, "within budget", pool, cost, needs_approval, observation,
        )
        return result, approval_id

    def _estimate(self, pool: str, estimated_cost):
        if estimated_cost is None:
            return float(self.config["default_reserve"][pool])
        if isinstance(estimated_cost, bool) or not isinstance(estimated_cost, (int, float)):
            return None
        if estimated_cost < 0:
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
                self.observations_path,
                now=now_dt,
                collector_secret=self._collector_secret,
            )
        except (OSError, ValueError):
            data = {"groups": []}
        for group in data.get("groups", []):
            if group.get("id") == pool:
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
    def _available(cls, pool: str, group: dict, *, target_currency: str | None = None) -> Decimal | None:
        metrics = [
            metric
            for metric in (group.get("metrics") or [])
            if metric.get("value") is not None
        ]
        if POOL_UNITS.get(pool) == "pct":
            values = [_to_decimal(metric["value"]) for metric in metrics]
            return min(values) if values else None
        if pool == "deepseek":
            expected_field = "balance_usd" if (target_currency or "CNY").upper() == "USD" else "balance_cny"
            for metric in metrics:
                if metric.get("field") == expected_field:
                    return _to_decimal(metric["value"])
            return None
        balances = [
            _to_decimal(metric["value"])
            for metric in metrics
            if any(hint in str(metric.get("label", "")).lower() for hint in cls._BALANCE_LABEL_HINTS)
        ]
        return min(balances) if balances else None

    def _reserved_decimal(self, *, now: float, pool: str | None = None, assignee: str | None = None) -> Decimal:
        query = (
            "SELECT estimated FROM reservations"
            " WHERE state = 'reserved' AND created_at >= ?"
        )
        params = [_day_start(now)]
        if pool is not None:
            query += " AND pool = ?"
            params.append(pool)
        if assignee is not None:
            query += " AND assignee = ?"
            params.append(assignee)
        rows = self._conn.execute(query, params).fetchall()
        return sum((_to_decimal(row[0]) for row in rows), Decimal("0"))

    def _committed_decimal(self, *, now: float, pool: str | None = None, assignee: str | None = None) -> Decimal:
        query = (
            "SELECT units FROM ledger"
            " WHERE kind = 'commit' AND at >= ?"
        )
        params = [_day_start(now)]
        if pool is not None:
            query += " AND pool = ?"
            params.append(pool)
        if assignee is not None:
            query += " AND assignee = ?"
            params.append(assignee)
        rows = self._conn.execute(query, params).fetchall()
        return sum((_to_decimal(row[0]) for row in rows), Decimal("0"))

    def _member_used_decimal(self, assignee: str, now: float) -> Decimal:
        return self._reserved_decimal(now=now, assignee=assignee) + self._committed_decimal(
            now=now, assignee=assignee
        )

    def _pool_used_decimal(self, pool: str, now: float) -> Decimal:
        return self._reserved_decimal(now=now, pool=pool) + self._committed_decimal(
            now=now, pool=pool
        )

    def _reserved_units(self, *, now: float, pool: str | None = None, assignee: str | None = None) -> float:
        query = (
            "SELECT COALESCE(SUM(estimated), 0) FROM reservations"
            " WHERE state = 'reserved' AND created_at >= ?"
        )
        params = [_day_start(now)]
        if pool is not None:
            query += " AND pool = ?"
            params.append(pool)
        if assignee is not None:
            query += " AND assignee = ?"
            params.append(assignee)
        return float(self._conn.execute(query, params).fetchone()[0] or 0.0)

    def _committed_units(self, *, now: float, pool: str | None = None, assignee: str | None = None) -> float:
        query = (
            "SELECT COALESCE(SUM(units), 0) FROM ledger"
            " WHERE kind = 'commit' AND at >= ?"
        )
        params = [_day_start(now)]
        if pool is not None:
            query += " AND pool = ?"
            params.append(pool)
        if assignee is not None:
            query += " AND assignee = ?"
            params.append(assignee)
        return float(self._conn.execute(query, params).fetchone()[0] or 0.0)

    def _member_used(self, assignee: str, now: float) -> float:
        return self._reserved_units(now=now, assignee=assignee) + self._committed_units(
            now=now, assignee=assignee
        )

    def _pool_used(self, pool: str, now: float) -> float:
        return self._reserved_units(now=now, pool=pool) + self._committed_units(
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
