"""Server-side Budget Gate and idempotent reservation ledger (Issue #11).

Adapted from the unversioned P0 reference asset (E:/MeowAI-DevTeam/meowteam/budget.py)
and aligned to origin/main + Issue #11 + PR #12 / PR #13 review (B1-B3, F1-F7):
- Fail-closed on UNKNOWN, UNVERIFIED source, INVALID TTL/expires_at, OVERSIZED/CORRUPT
  observation file, STALE/EXPIRED, missing required quota windows, EXHAUSTED, or
  unreservable quota.
- End-to-end exact Decimal arithmetic and SQLite TEXT decimal persistence (with safe
  idempotent migration from legacy REAL columns).
- Trusted collector allowlist + HMAC verification (including key_id rotation).
- Owner-confirmed account bindings in SQLite (`account_bindings`):
  - `gpt` ONLY maps to `antigravity_claude_gpt` when an active Owner-confirmed row exists.
  - `deepseek` ONLY passes when the signed observation's `account_binding.api_account_id`
    matches an active (non-revoked) Owner-confirmed row in `account_bindings`.
- Server-side assignee policy: `gemini-hydrogen` (paused) and `codex` (disabled) are
  rejected by server policy regardless of request or preflight parameters.
"""
from __future__ import annotations

import math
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
SUPPORTED_DEEPSEEK_CURRENCIES = ("CNY", "USD")

# Static assignee -> default pool mapping.
# Note: `gpt` is intentionally mapped to `dot` (no assumed sharing with Claude) unless
# an active Owner-confirmed account_binding maps `gpt` to `antigravity_claude_gpt`.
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
        "gemini": Decimal("1"),
        "antigravity_claude_gpt": Decimal("1"),
        "deepseek": Decimal("0.05"),
        "work_codex": Decimal("0.5"),
        "dot": Decimal("1"),
    },
    "daily_cap": {
        "gemini": Decimal("100"),
        "antigravity_claude_gpt": Decimal("100"),
        "deepseek": Decimal("10"),
        "work_codex": Decimal("100"),
        "dot": Decimal("0"),
    },
    "member_daily_cap": Decimal("20"),
    "task_cap": Decimal("5"),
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

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    assignee TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    pool TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    estimated TEXT NOT NULL,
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
    units TEXT NOT NULL,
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


def _parse_decimal_strict(value) -> Decimal | None:
    """Parse a finite non-negative Decimal; reject bool, NaN, Inf, negative, or invalid input."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, Decimal):
            dec = value
        elif isinstance(value, int):
            dec = Decimal(value)
        elif isinstance(value, float):
            if math.isnan(value) or math.isinf(value):
                return None
            dec = Decimal(str(value))
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            dec = Decimal(stripped)
        else:
            return None
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite() or dec < Decimal("0"):
        return None
    return dec


def _format_decimal(value: Decimal) -> str:
    """Render a finite Decimal as a canonical non-scientific string."""
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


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
                 collector_secret: bytes | None = None,
                 collector_keys: dict[str, bytes] | None = None):
        self.db_path = str(db_path)
        self.observations_path = Path(observations_path)
        self.config = _merge_config(config)
        self._clock = clock
        self._collector_secret = bytes(collector_secret) if collector_secret else None
        self._collector_keys = (
            {str(k): bytes(v) for k, v in collector_keys.items()}
            if collector_keys
            else None
        )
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
            self._migrate_real_columns()

    # ------------------------------------------------------------------ API

    def preflight(self, *, assignee: str, model: str = "", execution_id: str | None = None,
                  estimated_cost: Decimal | str | int | float | None = None,
                  require_approval: bool = False,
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
                estimated_cost: Decimal | str | int | float | None = None) -> dict:
        """Transactional reservation; idempotent per (assignee, execution_id)."""
        now = float(self._clock())
        with self._transaction():
            if not execution_id or not isinstance(execution_id, str):
                observation = {"status": "unknown", "checked_at": None, "source": None, "expires_at": None}
                result = self._result(
                    False, "CONFIG_INVALID", "execution_id is required",
                    ASSIGNEE_POOL.get(assignee), Decimal("0"),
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
                existing_est = _parse_decimal_strict(row["estimated"]) or Decimal("0")
                result = self._result(
                    True, None, "reservation already exists for this execution",
                    row["pool"], existing_est,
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
            estimated_str = result["estimated_cost"]
            if row is not None:
                reservation_id = row["reservation_id"]
                self._conn.execute(
                    "UPDATE reservations SET model = ?, pool = ?, estimated = ?, state = 'reserved',"
                    " created_at = ?, updated_at = ? WHERE reservation_id = ?",
                    (model, pool, estimated_str, now, now, reservation_id),
                )
            else:
                reservation_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO reservations(reservation_id, assignee, model, pool, execution_id,"
                    " estimated, state, created_at, updated_at) VALUES(?,?,?,?,?,?, 'reserved', ?, ?)",
                    (reservation_id, assignee, model, pool, execution_id, estimated_str, now, now),
                )
            return {**result, "reservation_id": reservation_id}

    def commit(self, reservation_id: str,
               actual_cost: Decimal | str | int | float | None = None) -> dict:
        """Confirm consumption; idempotent for the same reservation."""
        now = float(self._clock())
        with self._transaction():
            row = self._conn.execute(
                "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                return {"committed": False, "actual_cost": "0", "code": "CONFLICT",
                        "reason": "unknown reservation"}
            if row["state"] == "released":
                return {"committed": False, "actual_cost": "0", "code": "CONFLICT",
                        "reason": "reservation was released"}
            if row["state"] == "committed":
                recorded = self._conn.execute(
                    "SELECT units FROM ledger WHERE reservation_id = ? AND kind = 'commit'"
                    " ORDER BY id DESC LIMIT 1", (reservation_id,)
                ).fetchone()
                raw_actual = recorded["units"] if recorded is not None else row["estimated"]
                actual_dec = _parse_decimal_strict(raw_actual) or Decimal("0")
                return {"committed": True, "actual_cost": _format_decimal(actual_dec)}

            if actual_cost is None:
                actual_dec = _parse_decimal_strict(row["estimated"])
                if actual_dec is None:
                    return {"committed": False, "actual_cost": "0", "code": "CONFIG_INVALID",
                            "reason": "stored reservation estimate is invalid"}
            else:
                actual_dec = _parse_decimal_strict(actual_cost)
                if actual_dec is None:
                    return {"committed": False, "actual_cost": "0", "code": "CONFIG_INVALID",
                            "reason": "actual_cost must be a finite non-negative number"}

            actual_str = _format_decimal(actual_dec)
            self._conn.execute(
                "UPDATE reservations SET state = 'committed', updated_at = ? WHERE reservation_id = ?",
                (now, reservation_id),
            )
            self._conn.execute(
                "INSERT INTO ledger(reservation_id, assignee, pool, units, kind, at)"
                " VALUES(?,?,?,?, 'commit', ?)",
                (reservation_id, row["assignee"], row["pool"], actual_str, now),
            )
            return {"committed": True, "actual_cost": actual_str}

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
                (reservation_id, row["assignee"], row["pool"], "0", now),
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
        """Persist Owner-confirmed account binding (cannot be self-asserted via JSON)."""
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

    def revoke_account_binding(self, *, assignee: str, revoked_by: str = "owner") -> dict:
        """Revoke an active Owner-confirmed account binding."""
        if revoked_by != "owner":
            raise PermissionError("only owner can revoke account bindings")
        if assignee not in ASSIGNEE_POOL:
            raise ValueError(f"unknown assignee {assignee!r}")
        now = float(self._clock())
        with self._transaction():
            cur = self._conn.execute(
                "UPDATE account_bindings SET revoked_at = ?"
                " WHERE assignee = ? AND revoked_at IS NULL",
                (now, assignee),
            )
            revoked = cur.rowcount > 0
        return {
            "assignee": assignee,
            "revoked": revoked,
            "revoked_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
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
        """Pool / member balances plus recent alerts for the quota center (exact Decimal strings)."""
        now = float(self._clock())
        deepseek_currency = self._deepseek_currency()
        deepseek_unit = deepseek_currency.lower() if deepseek_currency else POOL_UNITS["deepseek"]
        with self._transaction():
            pools = {}
            for pool in POOLS:
                cap = _parse_decimal_strict(self.config["daily_cap"][pool]) or Decimal("0")
                reserved = self._reserved_decimal(now=now, pool=pool)
                committed = self._committed_decimal(now=now, pool=pool)
                remaining = max(Decimal("0"), cap - reserved - committed)
                pools[pool] = {
                    "unit": deepseek_unit if pool == "deepseek" else POOL_UNITS[pool],
                    "daily_cap": _format_decimal(cap),
                    "reserved": _format_decimal(reserved),
                    "committed": _format_decimal(committed),
                    "remaining": _format_decimal(remaining),
                }
            members = {}
            member_cap = _parse_decimal_strict(self.config["member_daily_cap"]) or Decimal("0")
            for assignee, default_pool in ASSIGNEE_POOL.items():
                pool = self._resolve_pool(assignee, now) or default_pool
                reserved = self._reserved_decimal(now=now, assignee=assignee)
                committed = self._committed_decimal(now=now, assignee=assignee)
                remaining = max(Decimal("0"), member_cap - reserved - committed)
                members[assignee] = {
                    "pool": pool,
                    "unit": deepseek_unit if pool == "deepseek" else POOL_UNITS[pool],
                    "daily_cap": _format_decimal(member_cap),
                    "reserved": _format_decimal(reserved),
                    "committed": _format_decimal(committed),
                    "remaining": _format_decimal(remaining),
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

    def _migrate_real_columns(self) -> None:
        """Idempotently migrate legacy SQLite REAL estimated/units columns to TEXT."""
        res_cols = {
            row["name"]: str(row["type"]).upper()
            for row in self._conn.execute("PRAGMA table_info(reservations)").fetchall()
        }
        ledger_cols = {
            row["name"]: str(row["type"]).upper()
            for row in self._conn.execute("PRAGMA table_info(ledger)").fetchall()
        }
        needs_res = res_cols.get("estimated") != "TEXT"
        needs_ledger = ledger_cols.get("units") != "TEXT"
        if not needs_res and not needs_ledger:
            return

        with self._transaction():
            if needs_res:
                self._conn.execute(
                    """
                    CREATE TABLE reservations_v2 (
                        reservation_id TEXT PRIMARY KEY,
                        assignee TEXT NOT NULL,
                        model TEXT NOT NULL DEFAULT '',
                        pool TEXT NOT NULL,
                        execution_id TEXT NOT NULL,
                        estimated TEXT NOT NULL,
                        state TEXT NOT NULL CHECK (state IN ('reserved', 'committed', 'released')),
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        UNIQUE(assignee, execution_id)
                    )
                    """
                )
                rows = self._conn.execute(
                    "SELECT reservation_id, assignee, model, pool, execution_id,"
                    " estimated, state, created_at, updated_at FROM reservations"
                ).fetchall()
                for row in rows:
                    dec = _parse_decimal_strict(row["estimated"])
                    est_str = _format_decimal(dec) if dec is not None else "0"
                    self._conn.execute(
                        "INSERT INTO reservations_v2(reservation_id, assignee, model, pool,"
                        " execution_id, estimated, state, created_at, updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            row["reservation_id"], row["assignee"], row["model"], row["pool"],
                            row["execution_id"], est_str, row["state"],
                            row["created_at"], row["updated_at"],
                        ),
                    )
                self._conn.execute("DROP TABLE reservations")
                self._conn.execute("ALTER TABLE reservations_v2 RENAME TO reservations")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_reservations_day ON reservations(state, created_at)"
                )

            if needs_ledger:
                self._conn.execute(
                    """
                    CREATE TABLE ledger_v2 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        reservation_id TEXT,
                        assignee TEXT NOT NULL,
                        pool TEXT NOT NULL,
                        units TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        at REAL NOT NULL
                    )
                    """
                )
                rows = self._conn.execute(
                    "SELECT id, reservation_id, assignee, pool, units, kind, at FROM ledger"
                ).fetchall()
                for row in rows:
                    dec = _parse_decimal_strict(row["units"])
                    units_str = _format_decimal(dec) if dec is not None else "0"
                    self._conn.execute(
                        "INSERT INTO ledger_v2(id, reservation_id, assignee, pool, units, kind, at)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (
                            row["id"], row["reservation_id"], row["assignee"],
                            row["pool"], units_str, row["kind"], row["at"],
                        ),
                    )
                self._conn.execute("DROP TABLE ledger")
                self._conn.execute("ALTER TABLE ledger_v2 RENAME TO ledger")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ledger_day ON ledger(kind, at)"
                )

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

    def _deepseek_currency(self) -> str | None:
        raw = self.config.get("deepseek_currency", "CNY")
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip().upper()
        if cleaned not in SUPPORTED_DEEPSEEK_CURRENCIES:
            return None
        return cleaned

    def _owner_account_binding(self, assignee: str, pool: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT account_id, confirmed_by, confirmed_at FROM account_bindings"
            " WHERE assignee = ? AND pool = ? AND confirmed_by = 'owner' AND revoked_at IS NULL",
            (assignee, pool),
        ).fetchone()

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
                None, Decimal("0"), needs_approval, empty_observation,
            )
            return result, None

        cost_dec = self._estimate(pool, estimated_cost)
        if cost_dec is None:
            result = self._result(
                False, "CONFIG_INVALID", "estimated_cost must be a finite non-negative number",
                pool, Decimal("0"), needs_approval, empty_observation,
            )
            return result, None

        target_currency = None
        if pool == "deepseek":
            target_currency = self._deepseek_currency()
            if target_currency is None:
                result = self._result(
                    False, "CONFIG_INVALID",
                    f"unsupported deepseek_currency {self.config.get('deepseek_currency')!r}; must be CNY or USD",
                    pool, cost_dec, needs_approval, empty_observation,
                )
                return result, None

        group = self._read_observation(pool, now)
        observation = self._obs_summary(group)

        if not target_enabled or not self._target_allowed(pool) or not self._assignee_allowed(assignee):
            result = self._result(
                False, "TARGET_DISABLED", f"assignee {assignee!r} / target {pool} is disabled by server policy",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        approval_id = None
        if needs_approval:
            approval_id = self._valid_approval(assignee, pool, now)
            if approval_id is None:
                result = self._result(
                    False, "APPROVAL_REQUIRED",
                    f"assignee {assignee!r} requires a one-time owner approval",
                    pool, cost_dec, True, observation,
                )
                return result, None

        status = observation["status"]
        if status in ("invalid_ttl", "oversized", "corrupt"):
            result = self._result(
                False, "CONFIG_INVALID", f"invalid quota observation ({status}) for {pool}",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        if status == "unknown":
            result = self._result(
                False, "QUOTA_UNKNOWN", f"no usable quota observation for {pool}",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        if status == "unverified":
            result = self._result(
                False, "QUOTA_UNVERIFIED", f"quota observation source for {pool} is not verifiable",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        if status == "exhausted" or group.get("is_available") is False:
            result = self._result(
                False, "QUOTA_EXHAUSTED", f"quota for {pool} reports unavailable/exhausted",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        if status != "snapshot":
            result = self._result(
                False, "QUOTA_STALE", f"quota observation for {pool} is stale ({status})",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        if group.get("connection_status") == "NOT_CONNECTED":
            result = self._result(
                False, "QUOTA_UNVERIFIED",
                f"{pool} collector account does not match agent account (NOT_CONNECTED)",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        if pool == "deepseek":
            binding = group.get("account_binding")
            api_account_id = (
                binding.get("api_account_id", "").strip()
                if isinstance(binding, dict) and isinstance(binding.get("api_account_id"), str)
                else ""
            )
            if not api_account_id:
                result = self._result(
                    False, "QUOTA_UNVERIFIED",
                    "deepseek observation missing account_binding.api_account_id (NOT_CONNECTED)",
                    pool, cost_dec, needs_approval, observation,
                )
                return result, None
            owner_binding = self._owner_account_binding(assignee, "deepseek")
            if owner_binding is None:
                result = self._result(
                    False, "QUOTA_UNVERIFIED",
                    "deepseek API account has no active owner-confirmed account_binding (NOT_CONNECTED)",
                    pool, cost_dec, needs_approval, observation,
                )
                return result, None
            if owner_binding["account_id"] != api_account_id:
                result = self._result(
                    False, "QUOTA_UNVERIFIED",
                    "deepseek observation api_account_id does not match owner-confirmed account_binding (NOT_CONNECTED)",
                    pool, cost_dec, needs_approval, observation,
                )
                return result, None

            obs_currency = group.get("currency")
            if not isinstance(obs_currency, str) or obs_currency.strip().upper() != target_currency:
                result = self._result(
                    False, "QUOTA_UNKNOWN",
                    f"deepseek observation currency {obs_currency!r} does not match configured {target_currency!r}",
                    pool, cost_dec, needs_approval, observation,
                )
                return result, None

        available = self._available(pool, group, target_currency=target_currency)
        if available is None:
            result = self._result(
                False, "QUOTA_UNKNOWN", f"quota metric for {pool} is empty",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        if available <= Decimal("0"):
            result = self._result(
                False, "QUOTA_EXHAUSTED", f"quota for {pool} is exhausted",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        pool_reserved = self._reserved_decimal(now=now, pool=pool)
        if pool_reserved + cost_dec > available:
            result = self._result(
                False, "QUOTA_EXHAUSTED",
                f"reserved ({_format_decimal(pool_reserved)}) + estimated ({_format_decimal(cost_dec)})"
                f" exceeds remaining quota {_format_decimal(available)} for {pool}",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        task_cap_dec = _parse_decimal_strict(self.config["task_cap"])
        if task_cap_dec is None:
            result = self._result(
                False, "CONFIG_INVALID", "task_cap must be a finite non-negative number",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        if cost_dec > task_cap_dec:
            result = self._result(
                False, "BUDGET_TASK",
                f"estimated cost {_format_decimal(cost_dec)} exceeds task cap {_format_decimal(task_cap_dec)}",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        member_cap = _parse_decimal_strict(self.config["member_daily_cap"])
        if member_cap is None:
            result = self._result(
                False, "CONFIG_INVALID", "member_daily_cap must be a finite non-negative number",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        member_used = self._member_used_decimal(assignee, now)
        if member_used + cost_dec > member_cap:
            result = self._result(
                False, "BUDGET_MEMBER",
                f"member {assignee!r} daily budget would exceed {_format_decimal(member_cap)}",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        pool_cap = _parse_decimal_strict(self.config["daily_cap"][pool])
        if pool_cap is None:
            result = self._result(
                False, "CONFIG_INVALID", f"daily_cap for {pool} must be a finite non-negative number",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None
        pool_used = self._pool_used_decimal(pool, now)
        if pool_used + cost_dec > pool_cap:
            result = self._result(
                False, "BUDGET_GLOBAL",
                f"pool {pool} daily budget would exceed {_format_decimal(pool_cap)}",
                pool, cost_dec, needs_approval, observation,
            )
            return result, None

        result = self._result(
            True, None, "within budget", pool, cost_dec, needs_approval, observation,
        )
        return result, approval_id

    def _estimate(self, pool: str, estimated_cost) -> Decimal | None:
        if estimated_cost is None:
            return _parse_decimal_strict(self.config["default_reserve"][pool])
        return _parse_decimal_strict(estimated_cost)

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
                collector_keys=self._collector_keys,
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
            values: list[Decimal] = []
            for metric in metrics:
                parsed = _parse_decimal_strict(metric["value"])
                if parsed is None:
                    return None
                values.append(parsed)
            return min(values) if values else None
        if pool == "deepseek":
            expected_field = "balance_usd" if (target_currency or "CNY").upper() == "USD" else "balance_cny"
            for metric in metrics:
                if metric.get("field") == expected_field:
                    return _parse_decimal_strict(metric["value"])
            return None
        balances: list[Decimal] = []
        for metric in metrics:
            if any(hint in str(metric.get("label", "")).lower() for hint in cls._BALANCE_LABEL_HINTS):
                parsed = _parse_decimal_strict(metric["value"])
                if parsed is None:
                    return None
                balances.append(parsed)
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
        total = Decimal("0")
        for row in rows:
            dec = _parse_decimal_strict(row[0])
            if dec is not None:
                total += dec
        return total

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
        total = Decimal("0")
        for row in rows:
            dec = _parse_decimal_strict(row[0])
            if dec is not None:
                total += dec
        return total

    def _member_used_decimal(self, assignee: str, now: float) -> Decimal:
        return self._reserved_decimal(now=now, assignee=assignee) + self._committed_decimal(
            now=now, assignee=assignee
        )

    def _pool_used_decimal(self, pool: str, now: float) -> Decimal:
        return self._reserved_decimal(now=now, pool=pool) + self._committed_decimal(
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
                estimated_cost: Decimal, needs_owner_approval: bool, observation: dict) -> dict:
        return {
            "allow": bool(allow),
            "code": code,
            "reason": reason,
            "pool": pool,
            "estimated_cost": _format_decimal(estimated_cost),
            "needs_owner_approval": bool(needs_owner_approval),
            "observation": {
                "status": observation.get("status", "unknown"),
                "checked_at": observation.get("checked_at"),
                "source": observation.get("source"),
                "expires_at": observation.get("expires_at"),
            },
        }
