"""Organisation model: groups, members and externally observed statuses (P0 contract section 2).

Standard library only. Every write runs inside a BEGIN IMMEDIATE transaction so
concurrent upserts stay idempotent and never fork a member row.

Status policy: a member is only ONLINE/IDLE/... because a real observation source
said so. A listening TCP port is not an observation, so port/ping/tcp sources are
rejected before any state is touched.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

STATUSES = ("ONLINE", "IDLE", "BUSY", "SLEEPING", "OFFLINE", "ERROR", "NEEDS_APPROVAL")
FORBIDDEN_STATUS_SOURCES = ("port", "ping", "tcp")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    group_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id TEXT,
    budget_cny REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    member_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    group_id TEXT NOT NULL,
    role TEXT NOT NULL,
    duties TEXT NOT NULL DEFAULT '',
    capabilities TEXT NOT NULL DEFAULT '[]',
    permissions TEXT NOT NULL DEFAULT '[]',
    client_kind TEXT NOT NULL DEFAULT '',
    client_endpoint TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    pool_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'OFFLINE'
        CHECK (status IN ('ONLINE', 'IDLE', 'BUSY', 'SLEEPING', 'OFFLINE', 'ERROR', 'NEEDS_APPROVAL')),
    status_source TEXT,
    status_at REAL,
    current_task TEXT,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_members_group ON members(group_id);
CREATE TABLE IF NOT EXISTS member_mcp_bindings (
    member_id TEXT PRIMARY KEY REFERENCES members(member_id),
    binding_id TEXT NOT NULL UNIQUE,
    bound_at REAL NOT NULL,
    status TEXT,
    observed_at REAL
);
"""

_MEMBER_COLUMNS = (
    "member_id, name, model, provider, group_id, role, duties, capabilities, permissions,"
    " client_kind, client_endpoint, session_id, pool_id, status, status_source, status_at,"
    " current_task, updated_at"
)


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _optional_text(value, field):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    return value


def _text_list(value, field):
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"{field} must be a list of strings") from exc
    if isinstance(value, (list, tuple)):
        items = list(value)
        for item in items:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"{field} must be a list of strings")
        return [item.strip() for item in items]
    raise ValueError(f"{field} must be a list of strings")


class OrgBindingConflict(ValueError):
    """An existing member already owns the requested MCP identity."""


class OrgStore:
    """SQLite-backed organisation tree with observation-gated status."""

    def __init__(self, db_path: Path | str):
        self.db_path = str(db_path)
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

    def upsert_group(self, group_id: str, name: str, parent_id: str | None = None,
                     budget_cny: float | None = None) -> dict:
        """Create or update a group. Repeating the same call never duplicates it."""
        group_id = _text(group_id, "group_id")
        name = _text(name, "name")
        if parent_id is not None:
            parent_id = _text(parent_id, "parent_id")
        if budget_cny is not None:
            if isinstance(budget_cny, bool) or not isinstance(budget_cny, (int, float)) or budget_cny < 0:
                raise ValueError("budget_cny must be a non-negative number")
            budget_cny = float(budget_cny)
        now = time.time()
        with self._transaction():
            if parent_id is not None:
                if parent_id == group_id:
                    raise ValueError("a group cannot be its own parent")
                self._require_group(parent_id)
                self._reject_group_cycle(group_id, parent_id)
            self._conn.execute(
                "INSERT INTO groups(group_id, name, parent_id, budget_cny, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(group_id) DO UPDATE SET"
                " name = excluded.name, parent_id = excluded.parent_id,"
                " budget_cny = excluded.budget_cny, updated_at = excluded.updated_at",
                (group_id, name, parent_id, budget_cny, now, now),
            )
            return self._group_row(group_id)

    def list_groups(self) -> list[dict]:
        """All groups, sorted by group_id, without member lists."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_id, name, parent_id, budget_cny, created_at, updated_at"
                " FROM groups ORDER BY group_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_member(self, member_id: str, name: str, model: str, provider: str,
                      group_id: str, role: str, duties: str = "", capabilities=None,
                      permissions=None, client_kind: str = "", client_endpoint: str = "",
                      session_id: str = "", pool_id: str = "",
                      status: str = "OFFLINE", *, mcp_binding_id: str | None = None,
                      keep_mcp_binding: bool = True) -> dict:
        """Create or update a member; default status is OFFLINE until observed."""
        member_id = _text(member_id, "member_id")
        name = _text(name, "name")
        model = _text(model, "model")
        provider = _text(provider, "provider")
        group_id = _text(group_id, "group_id")
        role = _text(role, "role")
        duties = _optional_text(duties, "duties")
        client_kind = _optional_text(client_kind, "client_kind")
        client_endpoint = _optional_text(client_endpoint, "client_endpoint")
        session_id = _optional_text(session_id, "session_id")
        pool_id = _optional_text(pool_id, "pool_id")
        capabilities = _text_list(capabilities, "capabilities")
        permissions = _text_list(permissions, "permissions")
        status = self._valid_status(status)
        with self._transaction():
            now = time.time()
            previous = self._conn.execute(
                "SELECT b.binding_id, m.client_kind, m.model, m.session_id "
                "FROM member_mcp_bindings b JOIN members m USING(member_id) WHERE b.member_id=?",
                (member_id,),
            ).fetchone()
            scope = (client_kind, model, session_id)
            if previous and keep_mcp_binding and mcp_binding_id is None:
                if scope != (previous["client_kind"], previous["model"], previous["session_id"]):
                    raise OrgBindingConflict("Changing a bound identity requires an explicit MCP binding or unbind.")
                mcp_binding_id = previous["binding_id"]
            if mcp_binding_id is not None:
                conflict = self._conn.execute(
                    "SELECT 1 FROM member_mcp_bindings b JOIN members m USING(member_id) "
                    "WHERE b.member_id<>? AND (b.binding_id=? OR (m.client_kind=? AND m.model=? AND m.session_id=?))",
                    (member_id, mcp_binding_id, *scope),
                ).fetchone()
                if conflict:
                    raise OrgBindingConflict("The MCP binding or its client/model/session already belongs to another member.")
            if self._group_row(group_id) is None:
                # A member cannot float outside the tree: materialise its group.
                self._conn.execute(
                    "INSERT INTO groups(group_id, name, parent_id, budget_cny, created_at, updated_at)"
                    " VALUES(?,?,NULL,NULL,?,?)",
                    (group_id, group_id, now, now),
                )
            self._conn.execute(
                "INSERT INTO members(" + _MEMBER_COLUMNS + ")"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)"
                " ON CONFLICT(member_id) DO UPDATE SET"
                " name = excluded.name, model = excluded.model, provider = excluded.provider,"
                " group_id = excluded.group_id, role = excluded.role, duties = excluded.duties,"
                " capabilities = excluded.capabilities, permissions = excluded.permissions,"
                " client_kind = excluded.client_kind,"
                " client_endpoint = excluded.client_endpoint,"
                " session_id = excluded.session_id, pool_id = excluded.pool_id,"
                " status = excluded.status,"
                " status_source = CASE WHEN members.status = excluded.status"
                "   THEN members.status_source ELSE 'upsert' END,"
                " status_at = CASE WHEN members.status = excluded.status"
                "   THEN members.status_at ELSE excluded.updated_at END,"
                " updated_at = excluded.updated_at",
                (
                    member_id, name, model, provider, group_id, role, duties,
                    json.dumps(capabilities, ensure_ascii=False),
                    json.dumps(permissions, ensure_ascii=False),
                    client_kind, client_endpoint, session_id, pool_id, status, now,
                ),
            )
            if previous and previous["binding_id"] != mcp_binding_id:
                self._conn.execute("DELETE FROM member_mcp_bindings WHERE member_id=?", (member_id,))
            if mcp_binding_id and (not previous or previous["binding_id"] != mcp_binding_id):
                self._conn.execute(
                    "INSERT INTO member_mcp_bindings(member_id,binding_id,bound_at) VALUES(?,?,?)",
                    (member_id, mcp_binding_id, now),
                )
            return self._member_row(member_id)

    def record_mcp_heartbeat(self, *, binding_id, client_app, model_id, session_id, status, observed_at):
        """Update an Owner-mapped member using server-authenticated scope and server time."""
        with self._transaction():
            self._conn.execute(
                "UPDATE member_mcp_bindings SET status=?, observed_at=? "
                "WHERE binding_id=? AND bound_at<=? AND (observed_at IS NULL OR observed_at<?) "
                "AND EXISTS (SELECT 1 FROM members m WHERE m.member_id=member_mcp_bindings.member_id "
                "AND m.client_kind=? AND m.model=? AND m.session_id=?)",
                (self._valid_status(status), observed_at, binding_id, observed_at, observed_at,
                 client_app, model_id, session_id),
            )

    def get_member(self, member_id: str) -> dict | None:
        """One member, or None when it was never registered."""
        with self._lock:
            return self._member_row(member_id)

    def list_members(self, group_id: str | None = None) -> list[dict]:
        """Members of one group (or all), sorted by member_id."""
        with self._lock:
            if group_id is None:
                rows = self._conn.execute(
                    "SELECT " + _MEMBER_COLUMNS + " FROM members ORDER BY member_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT " + _MEMBER_COLUMNS + " FROM members WHERE group_id = ? ORDER BY member_id",
                    (str(group_id),),
                ).fetchall()
        return [self._decode_member(row) for row in rows]

    def set_status(self, member_id: str, status: str, *, source: str,
                   observed_at: float | None = None) -> dict:
        """Record an observed status; port/ping/tcp evidence is refused outright."""
        if not isinstance(source, str) or not source.strip():
            raise ValueError("status source is required")
        normalised_source = source.strip().lower()
        if normalised_source in FORBIDDEN_STATUS_SOURCES:
            raise ValueError("status source not acceptable")
        status = self._valid_status(status)
        member_id = _text(member_id, "member_id")
        if observed_at is None:
            observed_at = time.time()
        elif isinstance(observed_at, bool) or not isinstance(observed_at, (int, float)):
            raise ValueError("observed_at must be an epoch number")
        with self._transaction():
            if self._member_row(member_id) is None:
                raise KeyError(member_id)
            now = time.time()
            self._conn.execute(
                "UPDATE members SET status = ?, status_source = ?, status_at = ?, updated_at = ?"
                " WHERE member_id = ?",
                (status, normalised_source, float(observed_at), now, member_id),
            )
            return self._member_row(member_id)

    def tree(self, *, active_mcp_ids: set[str] | None = None,
             now: float = 0, heartbeat_ttl: float = 0) -> dict:
        """Nested tree. Hub reads supply the current binding set and heartbeat TTL."""
        with self._lock:
            groups = [dict(row) for row in self._conn.execute(
                "SELECT group_id, name, parent_id, budget_cny, created_at, updated_at"
                " FROM groups ORDER BY group_id"
            ).fetchall()]
            members = self.list_members()
            if active_mcp_ids is not None:
                observations = {
                    row["member_id"]: row
                    for row in self._conn.execute("SELECT * FROM member_mcp_bindings")
                }
                for member in members:
                    obs = observations.get(member["member_id"])
                    active = obs is not None and obs["binding_id"] in active_mcp_ids
                    observed_at = obs["observed_at"] if obs is not None else None
                    fresh = active and observed_at is not None and 0 <= now - observed_at <= heartbeat_ttl
                    member.update(
                        mcp_binding_id=obs["binding_id"] if obs is not None else None,
                        mcp_binding_active=active,
                        status=obs["status"] if fresh else "OFFLINE",
                        status_source="mcp_heartbeat" if observed_at is not None else None,
                        status_at=observed_at,
                    )
        by_group: dict[str, list[dict]] = {}
        for member in members:
            by_group.setdefault(member.group_id if hasattr(member, "group_id") else member["group_id"], []).append(member)
        nodes = {}
        for group in groups:
            nodes[group["group_id"]] = {
                **group,
                "members": by_group.get(group["group_id"], []),
                "children": [],
            }
        roots = []
        for group in groups:
            node = nodes[group["group_id"]]
            parent = nodes.get(group["parent_id"]) if group["parent_id"] else None
            if parent is None:
                roots.append(node)
            else:
                parent["children"].append(node)
        return {"groups": roots}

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

    @staticmethod
    def _valid_status(status):
        if not isinstance(status, str) or status.strip() not in STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        return status.strip()

    def _require_group(self, group_id):
        if self._group_row(group_id) is None:
            raise ValueError(f"unknown parent group: {group_id!r}")

    def _reject_group_cycle(self, group_id, parent_id):
        seen = set()
        current = parent_id
        while current is not None and current not in seen:
            if current == group_id:
                raise ValueError("a group cannot be its own ancestor")
            seen.add(current)
            row = self._group_row(current)
            current = None if row is None else row["parent_id"]

    def _group_row(self, group_id):
        row = self._conn.execute(
            "SELECT group_id, name, parent_id, budget_cny, created_at, updated_at"
            " FROM groups WHERE group_id = ?",
            (group_id,),
        ).fetchone()
        return None if row is None else dict(row)

    def _member_row(self, member_id):
        row = self._conn.execute(
            "SELECT " + _MEMBER_COLUMNS + " FROM members WHERE member_id = ?",
            (member_id,),
        ).fetchone()
        return None if row is None else self._decode_member(row)

    @staticmethod
    def _decode_member(row):
        member = dict(row)
        for field in ("capabilities", "permissions"):
            raw = member.get(field) or "[]"
            try:
                value = json.loads(raw)
            except ValueError:
                value = []
            member[field] = value if isinstance(value, list) else []
        return member
