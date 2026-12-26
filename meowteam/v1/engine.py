"""V1 single-DB deterministic control engine (S1-01).

Sole business writer to `tasks`, `attempts`, `sessions`, and `events`.
All state transitions, idempotency checks, single-slot enforcement, audit overrides,
and append-only event records commit atomically inside BEGIN IMMEDIATE transactions.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable
from uuid import uuid4
from weakref import WeakValueDictionary

from .client_capabilities import list_client_capabilities, validate_client_entrypoint
from .handoff import (
    HANDOFF_TRIGGER_REASONS,
    assert_no_private_thought_fields,
    build_handoff_packet,
    evaluate_param_verification,
    normalize_observed_model_family,
)
from .migrations import apply_migrations
from .profiles import (
    DSH_EXECUTION_PROVIDER,
    TASK_KINDS,
    ModelProfilesRegistry,
    apply_model_toggles,
    effort_rank,
    load_model_profiles,
)
from .qa_evidence import (
    default_agy_brain_dir,
    inspect_dispatch_execution_model,
    parse_observed_antigravity_model,
)
from .quota_collector import read_and_validate_pool_snapshot
from .worktree import WorktreeManager

ACTIVE_ATTEMPT_STATUSES = ("QUEUED", "DISPATCHING", "RUNNING", "RECONCILING", "SUBMITTED")
TERMINAL_ATTEMPT_STATUSES = ("VERIFIED", "FAILED", "CANCELLED")
SUBSCRIPTION_STATES = ("AVAILABLE", "LOW", "COOLDOWN", "EXHAUSTED", "UNKNOWN")
TRUST_LEVELS = ("L1", "L2", "L3")
FORBIDDEN_CLIENT_STATUSES = frozenset({"VERIFIED", "MERGED", "CLOSED", "DONE"})
TRUSTED_STOP_SOURCES = frozenset(
    {
        "bridge_client",
        "bridge_adapter",
        "orchestrator",
        "codex_cli_adapter",
        "deepseek_harness_adapter",
        "antigravity_agentapi",
    }
)


class EngineError(Exception):
    def __init__(self, status: int, code: str, detail: str, *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.status = int(status)
        self.code = str(code)
        self.detail = str(detail)
        self.extra = dict(extra) if extra else {}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.extra:
            out.update(self.extra)
        return out


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ReadonlyTarget:
    member_id: str
    binding_id: str
    revision: str


@dataclass(frozen=True)
class DispatchIntent:
    """Digest of caller input, independent of a subsequently changed live route."""

    request_hash: str
    selection_hash: str | None

    @classmethod
    def from_request(cls, stage: str, actor: str, binding_id: str | None, body: dict[str, Any]):
        intent = dict(body)
        selection = intent.pop("selection", None)
        caller = "web" if (binding_id or "").startswith("web:") else binding_id
        return cls(_canonical_hash([stage, actor, caller, intent]),
                   _canonical_hash(selection) if selection else None)


def _clean_text(value: Any, field: str, *, required: bool = True, max_len: int = 2000) -> str:
    if value is None:
        if required:
            raise EngineError(422, "INVALID_REQUEST", f"{field} is required")
        return ""
    if not isinstance(value, str):
        raise EngineError(422, "INVALID_REQUEST", f"{field} must be a string")
    cleaned = value.strip()
    if required and not cleaned:
        raise EngineError(422, "INVALID_REQUEST", f"{field} cannot be empty")
    if len(cleaned) > max_len:
        raise EngineError(422, "INVALID_REQUEST", f"{field} exceeds maximum length {max_len}")
    return cleaned


class V1ControlEngine:
    """Single-DB V1 control engine enforcing frozen contract invariants."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        profiles: ModelProfilesRegistry | None = None,
        clock: Callable[[], float] | None = None,
        agy_brain_dir: Path | str | None = None,
        quota_observations_path: Path | str | None = None,
        collector_secret: bytes | None = None,
        expected_pool_accounts: dict[str, str] | None = None,
        require_attested_quota: bool = False,
        pool_low_policies: dict[str, dict[str, Any]] | None = None,
        low_threshold_pct: float = 20.0,
        enable_deepseek_dispatch: bool = False,
        enable_codex_dispatch: bool = False,
        enable_flagship_models: bool = False,
        enable_claude_dispatch: bool = False,
    ) -> None:
        self.db_path = str(db_path)
        self.profiles = profiles or load_model_profiles(
            enable_deepseek_dispatch=bool(enable_deepseek_dispatch),
            enable_codex_dispatch=bool(enable_codex_dispatch),
            enable_flagship_models=bool(enable_flagship_models),
            enable_claude_dispatch=bool(enable_claude_dispatch),
        )
        self._toggles_path: Path | None = (
            Path(self.db_path).parent / "model_toggles.json"
            if self.db_path != ":memory:"
            else None
        )
        if profiles is None and self._toggles_path is not None and self._toggles_path.is_file():
            try:
                saved_toggles = json.loads(self._toggles_path.read_text(encoding="utf-8"))
                if isinstance(saved_toggles, dict):
                    self.profiles = apply_model_toggles(self.profiles, saved_toggles)
            except Exception:
                pass
        self._clock = clock or time.time
        self.agy_brain_dir: Path = Path(agy_brain_dir) if agy_brain_dir is not None else default_agy_brain_dir()
        self.quota_observations_path = Path(quota_observations_path) if quota_observations_path is not None else None
        self.collector_secret = collector_secret
        self.direct_rows = None
        self.direct_reader = None
        self.require_attested_quota = require_attested_quota
        self.expected_pool_accounts = dict(expected_pool_accounts or {})
        self.pool_low_policies = {k: dict(v) for k, v in (pool_low_policies or {}).items()}
        self.low_threshold_pct = float(low_threshold_pct)
        self._lock = threading.RLock()
        self._attempt_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self._state_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._pending_notifications: list[dict[str, Any]] = []
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self.schema_version = apply_migrations(self._conn)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _now(self) -> float:
        return float(self._clock())

    def _now_iso(self) -> str:
        return _iso_from_ts(self._now())

    def _attempt_lock(self, attempt_id: str) -> threading.Lock:
        # The caller keeps a strong reference while waiting or holding the lock.
        with self._lock:
            lock = self._attempt_locks.get(attempt_id)
            if lock is None:
                lock = self._attempt_locks[attempt_id] = threading.Lock()
            return lock

    def add_state_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._state_listeners:
                self._state_listeners.append(callback)

    def remove_state_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if callback in self._state_listeners:
                self._state_listeners.remove(callback)

    @contextmanager
    def _tx(self):
        notifications: list[dict[str, Any]] = []
        listeners: list[Callable[[dict[str, Any]], None]] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.commit()
                if self._pending_notifications:
                    notifications = list(self._pending_notifications)
                    self._pending_notifications.clear()
                    listeners = list(self._state_listeners)
            except BaseException:
                self._pending_notifications.clear()
                self._conn.rollback()
                raise
        for note in notifications:
            for cb in listeners:
                try:
                    cb(note)
                except Exception:
                    pass

    def _append_event(
        self,
        conn: sqlite3.Connection,
        *,
        event_type: str,
        source: str,
        payload_summary: dict[str, Any],
        task_id: str | None = None,
        attempt_id: str | None = None,
        session_id: str | None = None,
        dispatch_id: str | None = None,
        report_id: str | None = None,
        payload_hash: str | None = None,
        evidence_ref: str | None = None,
    ) -> str:
        event_id = uuid4().hex
        conn.execute(
            """
            INSERT INTO events(
                event_id, task_id, attempt_id, session_id, dispatch_id,
                report_id, payload_hash, event_type, source, created_at,
                payload_summary, evidence_ref
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                task_id,
                attempt_id,
                session_id,
                dispatch_id,
                report_id,
                payload_hash,
                event_type,
                source,
                self._now_iso(),
                json.dumps(payload_summary, ensure_ascii=False, separators=(",", ":")),
                evidence_ref,
            ),
        )
        self._pending_notifications.append(
            {
                "kind": "event",
                "event_type": event_type,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "source": source,
                "payload": payload_summary,
            }
        )
        return event_id

    def _enqueue_outbox_with_flag(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        attempt_id: str | None,
        event_type: str,
        idempotency_key: str,
        payload: dict[str, Any] | None = None,
        available_at: float | None = None,
    ) -> tuple[str, bool]:
        outbox_id = f"ob-{uuid4().hex[:24]}"
        now_ts = self._now()
        now_iso = _iso_from_ts(now_ts)
        avail = float(available_at if available_at is not None else now_ts)
        body = payload or {}
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO pipeline_outbox(
                outbox_id, task_id, attempt_id, event_type, idempotency_key,
                payload_json, status, claim_version, retry_count, last_error,
                available_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, 0, NULL, ?, ?, ?)
            """,
            (
                outbox_id,
                task_id,
                attempt_id,
                event_type,
                idempotency_key,
                json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                avail,
                now_iso,
                now_iso,
            ),
        )
        if cur.rowcount == 0:
            existing = conn.execute(
                "SELECT outbox_id FROM pipeline_outbox WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            return (str(existing["outbox_id"]) if existing is not None else outbox_id), False
        self._pending_notifications.append(
            {
                "kind": "outbox",
                "outbox_id": outbox_id,
                "event_type": event_type,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "idempotency_key": idempotency_key,
                "payload": body,
            }
        )
        return outbox_id, True

    def _enqueue_outbox(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        attempt_id: str | None,
        event_type: str,
        idempotency_key: str,
        payload: dict[str, Any] | None = None,
        available_at: float | None = None,
    ) -> str:
        outbox_id, _ = self._enqueue_outbox_with_flag(
            conn,
            task_id=task_id,
            attempt_id=attempt_id,
            event_type=event_type,
            idempotency_key=idempotency_key,
            payload=payload,
            available_at=available_at,
        )
        return outbox_id

    def _audit_rejection(
        self,
        *,
        code: str,
        detail: str,
        source: str,
        task_id: str | None = None,
        attempt_id: str | None = None,
        session_id: str | None = None,
        dispatch_id: str | None = None,
    ) -> None:
        with self._tx() as conn:
            safe_task = None
            if task_id and conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
                safe_task = task_id
            safe_attempt = None
            if attempt_id and conn.execute("SELECT 1 FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone():
                safe_attempt = attempt_id
            safe_session = None
            if session_id and conn.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone():
                safe_session = session_id
            self._append_event(
                conn,
                event_type="audit.rejected",
                source=source,
                task_id=safe_task,
                attempt_id=safe_attempt,
                session_id=safe_session,
                dispatch_id=dispatch_id,
                payload_summary={"code": code, "detail": detail},
            )

    @staticmethod
    def _task_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["acceptance_criteria"] = json.loads(d.pop("acceptance_criteria_json") or "[]")
        d["dispatch_frozen"] = bool(d["dispatch_frozen"])
        if "in_scope_paths_json" in d:
            d["in_scope_paths"] = json.loads(d.pop("in_scope_paths_json") or "[]")
        if "out_of_scope_paths_json" in d:
            d["out_of_scope_paths"] = json.loads(d.pop("out_of_scope_paths_json") or "[]")
        return d

    @staticmethod
    def _attempt_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["cancel_requested"] = bool(d["cancel_requested"])
        return d

    @staticmethod
    def _handoff_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["packet"] = json.loads(d.pop("packet_json") or "{}")
        return d

    def get_client_capabilities(self) -> dict[str, Any]:
        return list_client_capabilities()

    # ------------------------------------------------------------------ Tasks

    def create_task(
        self,
        *,
        actor: str,
        objective: str,
        context: str = "",
        acceptance_criteria: list[str] | None = None,
        repo_ref: str = "",
        base_sha: str = "",
        verify_cmd_id: str = "",
        task_id: str | None = None,
        task_kind: str = "",
        idempotency_key: str | None = None,
        lane: str = "L1_STANDARD",
        preapproved_reviewer_model: str = "",
        preapproved_reviewer_effort: str = "",
        max_auto_reworks: int | None = None,
        in_scope_paths: list[str] | None = None,
        out_of_scope_paths: list[str] | None = None,
        leader_binding_id: str | None = None,
        leader_epoch: int | None = None,
    ) -> dict[str, Any]:
        if actor not in ("owner", "leader"):
            self._audit_rejection(code="AUTH_FAILED", detail="only owner or leader can create tasks", source=actor)
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 或 Leader 可创建任务")
        obj = _clean_text(objective, "objective", max_len=600)
        ctx = _clean_text(context, "context", required=False, max_len=12000)
        criteria = acceptance_criteria if acceptance_criteria is not None else ["完成任务并通过确定性验证"]
        if not isinstance(criteria, list) or not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
            raise EngineError(422, "INVALID_REQUEST", "acceptance_criteria must be a non-empty list of strings")
        clean_lane = str(lane or "L1_STANDARD").strip().upper()
        if clean_lane not in ("L0_READONLY", "L1_STANDARD", "L2_HIGH_RISK"):
            raise EngineError(422, "INVALID_REQUEST", f"invalid lane: {lane}")
        clean_reviewer = _clean_text(preapproved_reviewer_model, "preapproved_reviewer_model", required=False, max_len=64)
        clean_rev_effort = _clean_text(preapproved_reviewer_effort, "preapproved_reviewer_effort", required=False, max_len=32).lower()
        effective_max_reworks = (1 if clean_reviewer else 0) if max_auto_reworks is None else max_auto_reworks
        if (
            not isinstance(effective_max_reworks, int)
            or isinstance(effective_max_reworks, bool)
            or not 0 <= effective_max_reworks <= 1
        ):
            raise EngineError(422, "INVALID_REQUEST", "max_auto_reworks must be 0 or 1")
        def _clean_scope_list(raw_list: list[str] | None, field_name: str) -> list[str]:
            out: list[str] = []
            for p in (raw_list or []):
                norm = _clean_text(p, field_name, max_len=300).replace("\\", "/").strip("/")
                if not norm or ":" in norm or ".." in norm.split("/"):
                    raise EngineError(422, "INVALID_REQUEST", f"invalid relative scope path in {field_name}: {p}")
                out.append(norm)
            return out

        clean_in_scope = _clean_scope_list(in_scope_paths, "in_scope_paths")
        clean_out_scope = _clean_scope_list(out_of_scope_paths, "out_of_scope_paths")
        if task_kind and task_kind not in TASK_KINDS:
            raise EngineError(422, "INVALID_REQUEST", "不支持的任务类型")
        requested_id = _clean_text(task_id, "task_id", required=False, max_len=64)
        tid = requested_id or uuid4().hex
        values = {
            "objective": obj, "context": ctx,
            "acceptance_criteria_json": json.dumps([c.strip() for c in criteria], ensure_ascii=False),
            "repo_ref": _clean_text(repo_ref, "repo_ref", required=False, max_len=500),
            "base_sha": _clean_text(base_sha, "base_sha", required=False, max_len=64),
            "verify_cmd_id": _clean_text(verify_cmd_id, "verify_cmd_id", required=False, max_len=128),
            "lane": clean_lane, "task_kind": task_kind,
            "preapproved_reviewer_model": clean_reviewer,
            "preapproved_reviewer_effort": clean_rev_effort,
            "max_auto_reworks": effective_max_reworks,
            "in_scope_paths_json": json.dumps(clean_in_scope, ensure_ascii=False),
            "out_of_scope_paths_json": json.dumps(clean_out_scope, ensure_ascii=False),
        }
        if idempotency_key is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", idempotency_key):
                raise EngineError(422, "INVALID_REQUEST", "建单 Idempotency-Key 格式无效")
            # Web logins rotate on restart. Do not persist session IDs or raw keys.
            binding = leader_binding_id or ""
            caller = "web" if binding.startswith("web:") else binding
            key_hash = _canonical_hash(idempotency_key)
            request_hash = _canonical_hash([actor, caller, requested_id, values])
        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            if actor == "leader":
                self._verify_leader_fencing_tx(
                    conn, binding_id=leader_binding_id, claimed_epoch=leader_epoch, now=now
                )
            if idempotency_key is not None:
                prior = conn.execute(
                    "SELECT request_hash, task_id FROM task_registrations WHERE key_hash=?", (key_hash,)
                ).fetchone()
                if prior:
                    if prior["request_hash"] != request_hash:
                        raise EngineError(409, "IDEMPOTENCY_CONFLICT", "建单请求编号已用于其他任务内容或身份")
                    return {**self.get_task(prior["task_id"]), "creation_replayed": True}
            conn.execute(
                """
                INSERT INTO tasks(
                    task_id, objective, context, acceptance_criteria_json,
                    repo_ref, base_sha, verify_cmd_id, status, lane, task_kind,
                    preapproved_reviewer_model, preapproved_reviewer_effort,
                    max_auto_reworks, in_scope_paths_json, out_of_scope_paths_json,
                    created_at, updated_at
                ) VALUES (
                    :task_id, :objective, :context, :acceptance_criteria_json,
                    :repo_ref, :base_sha, :verify_cmd_id, 'OPEN', :lane, :task_kind,
                    :preapproved_reviewer_model, :preapproved_reviewer_effort,
                    :max_auto_reworks, :in_scope_paths_json, :out_of_scope_paths_json,
                    :now, :now
                )
                """,
                {**values, "task_id": tid, "now": now_iso},
            )
            if idempotency_key is not None:
                conn.execute(
                    "INSERT INTO task_registrations(key_hash,request_hash,task_id) VALUES (?,?,?)",
                    (key_hash, request_hash, tid),
                )
            self._append_event(
                conn,
                event_type="task.created",
                source=actor,
                task_id=tid,
                payload_summary={
                    "objective": obj,
                    "repo_ref": repo_ref,
                    "base_sha": base_sha,
                    "verify_cmd_id": verify_cmd_id,
                    "lane": clean_lane,
                    "task_kind": task_kind,
                    "preapproved_reviewer_model": clean_reviewer,
                    "max_auto_reworks": effective_max_reworks,
                },
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
        return self._task_dict(row)

    def update_task(
        self, *, actor: str, task_id: str, changes: dict[str, Any], revision: str | None = None,
    ) -> dict[str, Any]:
        if actor not in ("owner", "leader"):
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 或 Leader 可编辑任务")
        limits = {"objective": 600, "context": 12000, "repo_ref": 500}
        if not changes or changes.keys() - limits.keys() - {"acceptance_criteria"}:
            raise EngineError(422, "INVALID_REQUEST", "请提供可编辑的任务字段")
        patch = {}
        for key, value in changes.items():
            if key == "acceptance_criteria":
                if not isinstance(value, list) or not 1 <= len(value) <= 12:
                    raise EngineError(422, "INVALID_REQUEST", "需提供 1 至 12 条验收标准")
                patch[key] = [_clean_text(item, key, max_len=600) for item in value]
            else:
                patch[key] = _clean_text(value, key, required=key == "objective" or value is None,
                                         max_len=limits[key])
        with self._tx() as conn:
            task = self.get_task(task_id)
            if task["status"] != "OPEN" or task["active_attempt_id"] or task["dispatch_frozen"]:
                raise EngineError(409, "TASK_LOCKED", "仅可编辑未冻结且没有执行中的开放任务")
            if revision is not None and revision != task["updated_at"]:
                raise EngineError(409, "STALE_TASK", "任务已变化，请重新载入后编辑")
            changed = sorted(k for k in patch if patch[k] != task[k])
            if not changed:
                return task
            # Team proposals and dispatch previews are bound to this millisecond revision.
            updated = self._now_iso()
            if updated <= task["updated_at"]:
                updated = (datetime.fromisoformat(task["updated_at"]) + timedelta(milliseconds=1)).isoformat(
                    timespec="milliseconds"
                )
            before = {k: task[k] for k in changed}
            task.update(patch)
            conn.execute(
                "UPDATE tasks SET objective=?, context=?, repo_ref=?, acceptance_criteria_json=?, "
                "updated_at=? WHERE task_id=?",
                (task["objective"], task["context"], task["repo_ref"],
                 json.dumps(task["acceptance_criteria"], ensure_ascii=False), updated, task_id),
            )
            self._append_event(
                conn, event_type="task.updated", source=actor, task_id=task_id,
                payload_summary={"changed_fields": changed, "before_hash": _canonical_hash(before),
                                 "after_hash": _canonical_hash({k: task[k] for k in changed})},
            )
            return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise EngineError(404, "NOT_FOUND", f"task not found: {task_id}")
        return self._task_dict(row)

    def list_tasks(self, *, status: str | None = None, limit: int = 50,
                   with_attempt: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM tasks"
        if with_attempt:
            query = """
                SELECT tasks.*, a.model_id AS last_model_id, a.status AS last_attempt_status,
                       a.updated_at AS last_attempt_at, a.failure_reason AS last_failure_reason,
                       a.cancel_requested AS last_cancel_requested
                FROM tasks LEFT JOIN attempts a ON a.attempt_id = COALESCE(tasks.active_attempt_id, (
                    SELECT attempt_id FROM attempts WHERE task_id=tasks.task_id
                    ORDER BY created_at DESC, rowid DESC LIMIT 1
                ))
            """
        params: list[Any] = []
        if status is not None:
            query += " WHERE tasks.status = ?"
            params.append(status)
        query += " ORDER BY tasks.created_at DESC, tasks.task_id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._task_dict(r) for r in rows]

    def record_desktop_session_receipt(self, *, task_id: str, attempt_id: str, dispatch_id: str,
                                       external_session_id: str, selected_provider: str = "",
                                       selected_model: str = "", selected_effort: str = "",
                                       phase: str) -> dict[str, Any]:
        """Record a native session binding or accepted prompt, not a claim of running or completion."""
        event_type = {"BOUND": "attempt.desktop_session_bound",
                      "ACCEPTED": "attempt.desktop_prompt_accepted"}.get(phase)
        if event_type is None:
            raise EngineError(422, "INVALID_REQUEST", "unknown desktop receipt phase")
        details = {
            "entrypoint": "deepseek_harness_desktop",
            "external_session_id": _clean_text(external_session_id, "external_session_id", max_len=128),
            "selected_provider": str(selected_provider or "").strip()[:64],
            "selected_model": str(selected_model or "").strip()[:128],
            "selected_effort": str(selected_effort or "").strip()[:32],
            "execution_status": "desktop_session_bound" if phase == "BOUND" else "desktop_prompt_accepted",
        }
        with self._tx() as conn:
            att = conn.execute(
                "SELECT a.*,t.active_attempt_id FROM attempts a JOIN tasks t ON t.task_id=a.task_id "
                "WHERE a.task_id=? AND a.attempt_id=? AND a.dispatch_id=?",
                (task_id, attempt_id, dispatch_id),
            ).fetchone()
            if att is None or att["client_entrypoint"] != "deepseek_harness_desktop":
                raise EngineError(403, "SESSION_MISMATCH", "desktop receipt does not match a managed dispatch")
            previous = conn.execute(
                "SELECT event_id,payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                "AND event_type=? LIMIT 1", (task_id, attempt_id, dispatch_id, event_type),
            ).fetchone()
            if previous:
                if json.loads(previous["payload_summary"]) != details:
                    raise EngineError(409, "IDEMPOTENCY_CONFLICT", "desktop receipt changed")
                return {"outcome": "DUPLICATE", "event_id": previous["event_id"]}
            if (att["active_attempt_id"] != attempt_id or att["status"] not in ("QUEUED", "DISPATCHING", "RUNNING")
                    or att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now()):
                raise EngineError(409, "INVALID_STATE", "desktop receipt arrived after cancellation or expiry")
            if phase == "ACCEPTED":
                bound = conn.execute(
                    "SELECT payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                    "AND event_type='attempt.desktop_session_bound' LIMIT 1", (task_id, attempt_id, dispatch_id),
                ).fetchone()
                if not bound:
                    raise EngineError(409, "ACK_REQUIRED", "native prompt receipt requires a durable session binding")
                expected = {**details, "execution_status": "desktop_session_bound"}
                if json.loads(bound["payload_summary"]) != expected:
                    raise EngineError(409, "SESSION_MISMATCH", "native prompt receipt does not match the session binding")
            event_id = self._append_event(
                conn, event_type=event_type, source="deepseek_adapter", payload_summary=details,
                task_id=task_id, attempt_id=attempt_id, session_id=att["session_id"],
                dispatch_id=dispatch_id, evidence_ref=f"dsh-desktop://{external_session_id}",
            )
            return {"outcome": "RECORDED", "event_id": event_id}

    def list_events(self, *, task_id: str | None = None, after_seq: int = 0, limit: int = 100,
                    latest: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM events WHERE seq > ?"
        params: list[Any] = [int(after_seq)]
        if task_id is not None:
            query += " AND task_id = ?"
            params.append(task_id)
        query += " ORDER BY seq DESC LIMIT ?" if latest else " ORDER BY seq ASC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload_summary"] = json.loads(d["payload_summary"])
            out.append(d)
        return out[::-1] if latest else out

    # --------------------------------------------------- Subscription Pool & Override

    def set_pool_state(
        self,
        *,
        pool_id: str,
        availability: str,
        max_slots: int | None = None,
        ttl_seconds: float | None = 900.0,
        source: str = "observation",
        expires_at: float | None = None,
        checked_at: str | None = None,
    ) -> dict[str, Any]:
        avail = availability.strip().upper()
        if avail not in SUBSCRIPTION_STATES:
            raise EngineError(422, "INVALID_REQUEST", f"invalid availability: {availability}")
        now = self._now()
        now_iso = _iso_from_ts(now)
        resolved_checked_at = checked_at or now_iso
        if expires_at is not None:
            resolved_expires_at: float | None = float(expires_at)
        else:
            resolved_expires_at = (now + float(ttl_seconds)) if (ttl_seconds is not None and avail in ("AVAILABLE", "LOW")) else None
        with self._tx() as conn:
            existing = conn.execute("SELECT max_slots FROM pool_states WHERE pool_id=?", (pool_id,)).fetchone()
            slots = int(max_slots) if max_slots is not None else (int(existing["max_slots"]) if existing else 1)
            if slots < 0:
                raise EngineError(422, "INVALID_REQUEST", "max_slots must be >= 0")
            conn.execute(
                """
                INSERT INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pool_id) DO UPDATE SET
                    availability=excluded.availability,
                    max_slots=excluded.max_slots,
                    checked_at=excluded.checked_at,
                    expires_at=excluded.expires_at,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (pool_id, avail, slots, resolved_checked_at, resolved_expires_at, source, now_iso),
            )
            self._append_event(
                conn,
                event_type="pool.state_updated",
                source=source,
                payload_summary={
                    "pool_id": pool_id,
                    "availability": avail,
                    "max_slots": slots,
                    "checked_at": resolved_checked_at,
                    "expires_at": resolved_expires_at,
                },
            )
        return self.get_pool_state(pool_id, auto_sync=False)

    def _low_policy_for(self, pool_id: str) -> tuple[int, float]:
        pol = self.pool_low_policies.get(pool_id) or {}
        low_max_slots = max(1, int(pol.get("max_slots", 1)))
        low_min_interval = max(0.0, float(pol.get("min_interval_seconds", 0.0)))
        return low_max_slots, low_min_interval

    def sync_pool_from_observations(
        self,
        pool_id: str = "gemini",
        *,
        observations_path: Path | str | None = None,
        collector_secret: bytes | None = None,
        expected_account_ref: str | None = None,
        normal_max_slots: int | None = None,
    ) -> dict[str, Any]:
        """Validate signed collector snapshot for `pool_id` and sync into `pool_states`.

        Guarantees:
        - Verifies HMAC signature, collector allowlist, and target subscription-pool identity.
        - Preserves the snapshot's original `checked_at` & `expires_at` strictly (re-importing NEVER extends TTL).
        - Fails closed to `UNKNOWN` (preserving expired timestamp when expired) on any verification failure.
        """
        path = Path(observations_path) if observations_path is not None else self.quota_observations_path
        secret = collector_secret if collector_secret is not None else self.collector_secret
        quota_pool = self._quota_pool_id(pool_id)
        exp_acct = expected_account_ref if expected_account_ref is not None else self.expected_pool_accounts.get(quota_pool)
        now = self._now()
        now_iso = _iso_from_ts(now)

        if path is None:
            return {"synced": False, "code": "QUOTA_MISSING", "detail": "quota_observations_path not configured", "pool": self.get_pool_state(pool_id, auto_sync=False)}

        verdict = read_and_validate_pool_snapshot(
            path, direct_rows=self.direct_rows,
            pool_id=quota_pool,
            collector_secret=secret,
            now_ts=now,
            expected_account_ref=exp_acct,
            require_attested_identity=self.require_attested_quota,
            low_threshold_pct=self.low_threshold_pct,
        )
        low_max_slots, _ = self._low_policy_for(pool_id)

        with self._tx() as conn:
            existing = conn.execute("SELECT * FROM pool_states WHERE pool_id=?", (pool_id,)).fetchone()
            base_slots = int(normal_max_slots) if normal_max_slots is not None else (
                max(1, int(existing["max_slots"])) if existing and int(existing["max_slots"]) > 0 else 1
            )
            if verdict["ok"]:
                avail = str(verdict["availability"])
                if avail in ("EXHAUSTED", "COOLDOWN"):
                    slots = 0
                elif avail == "LOW":
                    slots = min(base_slots, low_max_slots)
                else:
                    slots = base_slots
                src_label = verdict["source"] if self.direct_rows is not None else f"{verdict['source']}:{verdict['account_ref']}"
                snap_checked = str(verdict["checked_at"])
                snap_expires = float(verdict["expires_at"])
                # Avoid noisy duplicate audit events when re-importing identical unchanged snapshot
                unchanged = bool(
                    existing is not None
                    and str(existing["availability"]) == avail
                    and int(existing["max_slots"]) == slots
                    and str(existing["checked_at"] or "") == snap_checked
                    and existing["expires_at"] is not None
                    and abs(float(existing["expires_at"]) - snap_expires) < 1e-6
                    and str(existing["source"] or "") == src_label
                )
                conn.execute(
                    """
                    INSERT INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pool_id) DO UPDATE SET
                        availability=excluded.availability,
                        max_slots=excluded.max_slots,
                        checked_at=excluded.checked_at,
                        expires_at=excluded.expires_at,
                        source=excluded.source,
                        updated_at=excluded.updated_at
                    """,
                    (pool_id, avail, slots, snap_checked, snap_expires, src_label, now_iso),
                )
                if not unchanged:
                    self._append_event(
                        conn,
                        event_type="pool.snapshot_synced",
                        source=src_label,
                        payload_summary={
                            "pool_id": pool_id,
                            "availability": avail,
                            "max_slots": slots,
                            "checked_at": snap_checked,
                            "expires_at": snap_expires,
                            "metrics": verdict.get("metrics", {}),
                        },
                    )
                pool_out = self._effective_pool_state(conn, pool_id, now)
                return {"synced": True, "code": "OK", "unchanged": unchanged, "pool": pool_out, "metrics": verdict.get("metrics", {})}

            # Verification failed or snapshot expired -> fail closed to UNKNOWN (never renew TTL!)
            fail_code = str(verdict["code"])
            fail_exp = float(verdict["expires_at"]) if verdict.get("expires_at") is not None else None
            fail_checked = str(verdict.get("checked_at") or "") or None
            fail_src = f"rejected:{fail_code}"
            conn.execute(
                """
                INSERT INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at)
                VALUES (?, 'UNKNOWN', ?, ?, ?, ?, ?)
                ON CONFLICT(pool_id) DO UPDATE SET
                    availability='UNKNOWN',
                    max_slots=excluded.max_slots,
                    checked_at=excluded.checked_at,
                    expires_at=excluded.expires_at,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (pool_id, base_slots, fail_checked, fail_exp, fail_src, now_iso),
            )
            self._append_event(
                conn,
                event_type="pool.sync_rejected",
                source=fail_src,
                payload_summary={
                    "pool_id": pool_id,
                    "code": fail_code,
                    "detail": str(verdict.get("detail") or ""),
                    "expires_at": fail_exp,
                },
            )
            pool_out = self._effective_pool_state(conn, pool_id, now)
            return {"synced": False, "code": fail_code, "detail": str(verdict.get("detail") or ""), "pool": pool_out}

    async def refresh_for_dispatch(self, model: str):
        if self.direct_reader is None:
            return
        profile = self.profiles.get(model)
        if profile:
            pool = "work_codex" if profile.client_app == "chatgpt" else profile.pool
            await self.direct_reader.refresh_pool(self._quota_pool_id(pool))

    def _quota_pool_id(self, pool_id: str) -> str:
        if self.require_attested_quota and pool_id == "claude":
            return "antigravity_claude_gpt"
        return pool_id

    def _effective_pool_state(self, conn: sqlite3.Connection, pool_id: str, now: float) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM pool_states WHERE pool_id=?", (pool_id,)).fetchone()
        if row is None:
            return {
                "pool_id": pool_id,
                "availability": "UNKNOWN",
                "effective_availability": "UNKNOWN",
                "expired": False,
                "max_slots": 0,
                "effective_max_slots": 0,
                "in_use_slots": 0,
                "checked_at": None,
                "expires_at": None,
                "source": "unregistered",
            }
        quota_pool = self._quota_pool_id(pool_id)
        members = ("claude", quota_pool) if self.require_attested_quota and quota_pool == "antigravity_claude_gpt" else (pool_id,)
        status_marks = ",".join("?" for _ in ACTIVE_ATTEMPT_STATUSES)
        pool_marks = ",".join("?" for _ in members)
        in_use = int(
            conn.execute(
                f"SELECT COUNT(*) FROM attempts WHERE pool_id IN ({pool_marks}) AND status IN ({status_marks})",
                (*members, *ACTIVE_ATTEMPT_STATUSES),
            ).fetchone()[0]
        )
        raw_avail = str(row["availability"])
        expires_at = row["expires_at"]
        expired = bool(
            expires_at is not None
            and float(expires_at) <= now
            and raw_avail in ("AVAILABLE", "LOW", "COOLDOWN", "UNKNOWN")
        )
        effective = "UNKNOWN" if expired else raw_avail
        if self.require_attested_quota:
            verdict = read_and_validate_pool_snapshot(
                self.quota_observations_path, direct_rows=self.direct_rows, pool_id=quota_pool, collector_secret=self.collector_secret,
                now_ts=now, expected_account_ref=self.expected_pool_accounts.get(quota_pool),
                require_attested_identity=True, low_threshold_pct=self.low_threshold_pct,
            ) if self.quota_observations_path is not None else {"ok": False}
            if not verdict["ok"]:
                effective = "UNKNOWN"
                expired = verdict.get("code") == "QUOTA_EXPIRED"
            elif effective in ("AVAILABLE", "LOW") and verdict["availability"] != "AVAILABLE":
                effective = verdict["availability"]
        raw_slots = int(row["max_slots"])
        low_max_slots, low_min_interval = self._low_policy_for(pool_id)
        if effective in ("EXHAUSTED", "COOLDOWN"):
            eff_slots = 0
        elif effective == "LOW":
            eff_slots = min(raw_slots, low_max_slots)
        else:
            eff_slots = raw_slots
        return {
            "pool_id": pool_id,
            "availability": raw_avail,
            "effective_availability": effective,
            "expired": expired,
            "max_slots": raw_slots,
            "effective_max_slots": eff_slots,
            "low_min_interval_seconds": low_min_interval,
            "in_use_slots": in_use,
            "checked_at": row["checked_at"],
            "expires_at": expires_at,
            "source": row["source"],
        }

    def get_pool_state(self, pool_id: str, *, auto_sync: bool = True) -> dict[str, Any]:
        if (auto_sync and self.quota_observations_path is not None and self.collector_secret is not None
                and (self.require_attested_quota or pool_id in ("gemini", "deepseek"))):
            if self.direct_rows is not None or self.quota_observations_path.is_file():
                self.sync_pool_from_observations(pool_id)
        with self._lock:
            return self._effective_pool_state(self._conn, pool_id, self._now())

    def grant_audit_override(
        self,
        *,
        actor: str,
        reason: str,
        account_ref: str,
        pool_id: str,
        task_id: str,
        ttl_seconds: float = 300.0,
        target_attempt_id: str | None = None,
    ) -> dict[str, Any]:
        if actor != "owner":
            self._audit_rejection(code="AUTH_FAILED", detail="only owner can grant audit override", source=actor, task_id=task_id)
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可执行额度审计放行")
        clean_reason = _clean_text(reason, "reason", max_len=500)
        clean_account = _clean_text(account_ref, "account_ref", max_len=200)
        if ttl_seconds <= 0 or ttl_seconds > 86400:
            raise EngineError(422, "INVALID_REQUEST", "ttl_seconds must be within (0, 86400]")
        now = self._now()
        if self.quota_observations_path is not None and self.collector_secret is not None and pool_id in ("gemini", "deepseek"):
            if self.direct_rows is not None or self.quota_observations_path.is_file():
                self.sync_pool_from_observations(pool_id)
        override_id = uuid4().hex
        expires_at = now + float(ttl_seconds)
        now_iso = _iso_from_ts(now)
        with self._tx() as conn:
            if not conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
                raise EngineError(404, "NOT_FOUND", f"task not found: {task_id}")
            pool = self._effective_pool_state(conn, pool_id, now)
            if pool["effective_availability"] in ("EXHAUSTED", "COOLDOWN"):
                raise EngineError(
                    409,
                    "OVERRIDE_FORBIDDEN_FOR_STATE",
                    f"pool {pool_id} is {pool['effective_availability']}; Owner audit override is only allowed for UNKNOWN or expired quota",
                )
            conn.execute(
                """
                INSERT INTO audit_overrides(
                    override_id, actor, reason, account_ref, pool_id, task_id,
                    target_attempt_id, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (override_id, actor, clean_reason, clean_account, pool_id, task_id, target_attempt_id, expires_at, now_iso),
            )
            self._append_event(
                conn,
                event_type="gate.override_granted",
                source=actor,
                task_id=task_id,
                payload_summary={
                    "override_id": override_id,
                    "pool_id": pool_id,
                    "account_ref": clean_account,
                    "reason": clean_reason,
                    "expires_at": expires_at,
                },
            )
            row = conn.execute("SELECT * FROM audit_overrides WHERE override_id=?", (override_id,)).fetchone()
        return dict(row)

    # ------------------------------------------------------------ Sessions

    @staticmethod
    def _check_mcp_session(conn, session, binding_id, model, now):
        """Check both credentials in the same transaction that will consume the report."""
        if (not session or session["status"] != "ACTIVE" or session["trust_level"] not in ("L2", "L3")
                or not binding_id or session["mcp_binding_id"] != binding_id
                or session["requested_model"] != model
                or (session["token_expires_at"] is not None and session["token_expires_at"] <= now)):
            raise EngineError(403, "SESSION_MISMATCH", "MCP 专属执行会话不匹配、失效或已过期")
        binding = conn.execute(
            "SELECT client_app, model_id, session_id FROM cockpit_mcp_bindings WHERE binding_id=? "
            "AND status='ACTIVE' AND (expires_at IS NULL OR expires_at>?)", (binding_id, now),
        ).fetchone()
        if (not binding or binding["model_id"] != model
                or session["adapter_id"] != binding["client_app"] + "-mcp"
                or session["external_session_ref"] != binding["session_id"]):
            raise EngineError(403, "SESSION_MISMATCH", "原 MCP 凭据已撤销、过期或与当前会话不匹配")

    def _check_dispatch_session(self, conn, session, model, now):
        if session["mcp_member_id"] is not None:
            raise EngineError(403, "SESSION_MISMATCH", "只读派单会话不可复用")
        if session["adapter_id"].endswith("-mcp"):
            self._check_mcp_session(conn, session, session["mcp_binding_id"], model, now)

    def bind_session(
        self,
        *,
        adapter_id: str,
        provider_account_ref: str,
        external_session_ref: str,
        trust_level: str,
        requested_model: str,
        requested_effort: str,
        verified_model: str | None = None,
        verified_effort: str | None = None,
        verification_basis: str = "",
        session_token: str | None = None,
        token_ttl_seconds: float = 900.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if trust_level not in TRUST_LEVELS:
            raise EngineError(422, "INVALID_REQUEST", f"invalid trust_level: {trust_level}")
        # Reject binding whenever independently verifiable params contradict requested params.
        if verified_model is not None and verified_model.strip().lower() != requested_model.strip().lower():
            self._audit_rejection(
                code="SESSION_MISMATCH",
                detail=f"verified_model {verified_model} != requested_model {requested_model}",
                source=adapter_id,
            )
            raise EngineError(403, "SESSION_MISMATCH", "可验证模型与请求模型不一致，拒绝会话绑定")
        if verified_effort is not None and verified_effort.strip().lower() != requested_effort.strip().lower():
            self._audit_rejection(
                code="SESSION_MISMATCH",
                detail=f"verified_effort {verified_effort} != requested_effort {requested_effort}",
                source=adapter_id,
            )
            raise EngineError(403, "SESSION_MISMATCH", "可验证档位与请求档位不一致，拒绝会话绑定")
        if trust_level == "L3" and (verified_model is None or verified_effort is None):
            raise EngineError(422, "INVALID_REQUEST", "L3 trust requires independently verified model and effort")

        sid = session_id or uuid4().hex
        now = self._now()
        now_iso = _iso_from_ts(now)
        token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest() if session_token else None
        token_exp = (now + float(token_ttl_seconds)) if token_hash or adapter_id == "antigravity-8766" else None
        with self._tx() as conn:
            binding_id = None
            if adapter_id.strip().endswith("-mcp"):
                active = conn.execute(
                    "SELECT binding_id FROM cockpit_mcp_bindings WHERE client_app=? AND model_id=? "
                    "AND session_id=? AND status='ACTIVE' AND (expires_at IS NULL OR expires_at>?) LIMIT 2",
                    (adapter_id.strip()[:-4], requested_model.strip().lower(), external_session_ref.strip(), self._now()),
                ).fetchall()
                if len(active) != 1:
                    raise EngineError(403, "SESSION_MISMATCH", "MCP 会话需要唯一有效的专属凭据")
                binding_id = active[0]["binding_id"]
            conn.execute(
                """
                INSERT INTO sessions(
                    session_id, adapter_id, provider_account_ref, external_session_ref,
                    status, trust_level, requested_model, requested_effort,
                    verified_model, verified_effort, verification_basis,
                    session_token_hash, token_expires_at, last_heartbeat_at, created_at, updated_at, mcp_binding_id
                ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    _clean_text(adapter_id, "adapter_id", max_len=128),
                    _clean_text(provider_account_ref, "provider_account_ref", required=False, max_len=200),
                    _clean_text(external_session_ref, "external_session_ref", max_len=256),
                    trust_level,
                    requested_model.strip().lower(),
                    requested_effort.strip().lower(),
                    verified_model.strip().lower() if verified_model is not None else None,
                    verified_effort.strip().lower() if verified_effort is not None else None,
                    _clean_text(verification_basis, "verification_basis", required=False, max_len=500),
                    token_hash,
                    token_exp,
                    now,
                    now_iso,
                    now_iso,
                    binding_id,
                ),
            )
            self._append_event(
                conn,
                event_type="session.bound",
                source=adapter_id,
                session_id=sid,
                payload_summary={
                    "adapter_id": adapter_id,
                    "trust_level": trust_level,
                    "requested_model": requested_model,
                    "requested_effort": requested_effort,
                    "verified_model": verified_model,
                    "verified_effort": verified_effort,
                },
            )
            row = conn.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
        return dict(row)

    def mark_session_lost(self, *, session_id: str, reason: str, source: str = "bridge") -> dict[str, Any]:
        """Mark session LOST without auto-failing or re-dispatching active attempts."""
        now_iso = self._now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
            if row is None:
                raise EngineError(404, "NOT_FOUND", f"session not found: {session_id}")
            conn.execute(
                "UPDATE sessions SET status='LOST', updated_at=? WHERE session_id=?",
                (now_iso, session_id),
            )
            self._append_event(
                conn,
                event_type="session.lost",
                source=source,
                session_id=session_id,
                payload_summary={"reason": reason},
            )
            updated = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        return dict(updated)

    # ------------------------------------------------------------ Dispatch & Lease

    @staticmethod
    def _last_return(conn, task_id):
        prior = conn.execute(
            "SELECT payload_summary FROM events WHERE task_id=? AND event_type='task.reopened' "
            "ORDER BY seq DESC LIMIT 1", (task_id,),
        ).fetchone()
        return json.loads(prior[0]) if prior else {}

    @staticmethod
    def _invalidated_candidate(conn, task_id, sha):
        # Returning/reopening a candidate revokes that exact SHA for this task permanently.
        # Looking only at the newest return lets a later iteration resurrect an older rejection.
        return bool(conn.execute(
            "SELECT 1 FROM events WHERE task_id=? AND event_type='task.reopened' "
            "AND json_extract(payload_summary,'$.invalidated_commit_sha')=? LIMIT 1", (task_id, sha),
        ).fetchone())

    @staticmethod
    def _qa_dispatch_binding(conn, att):
        row = conn.execute(
            "SELECT payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type='qa.dispatched' ORDER BY seq LIMIT 1",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def review_constraints(self, task) -> dict:
        """Only a scoped reviewer verdict can require rework. No new queue or launch authority."""
        with self._lock:
            executor = self._last_return(self._conn, task["task_id"]).get("rework_executor")
            rejected = passed = started = False
            if task["verified_attempt_id"]:
                candidate = self._conn.execute(
                    "SELECT * FROM attempts WHERE task_id=? AND attempt_id=?",
                    (task["task_id"], task["verified_attempt_id"]),
                ).fetchone()
                rows = self._conn.execute(
                    "SELECT e.event_type,e.payload_summary, EXISTS (SELECT 1 FROM events b "
                    "WHERE b.task_id=e.task_id AND b.dispatch_id=e.dispatch_id AND b.attempt_id=e.attempt_id "
                    "AND b.session_id=e.session_id AND b.event_type='bridge.writer_bound' "
                    "AND b.source=e.source AND e.source='antigravity-8766') AS trusted, "
                    "(e.source='codex_cli_adapter' AND a.pool_id='work_codex' "
                    "AND a.client_entrypoint='codex_cli_exec') AS managed_codex, "
                    "(e.source='deepseek_adapter' AND a.pool_id='deepseek' "
                    "AND a.client_entrypoint IN ('deepseek_harness_headless', 'deepseek_harness_desktop')) AS managed_deepseek,"
                    "a.attempt_id FROM events e "
                    "JOIN attempts a ON a.attempt_id=e.attempt_id AND a.dispatch_id=e.dispatch_id "
                    "WHERE e.task_id=? AND a.task_id=e.task_id AND a.commit_sha=? "
                    "AND e.event_type IN ('qa.dispatched','qa.passed','qa.failed') ORDER BY e.seq",
                    (task["task_id"], task["verified_commit_sha"]),
                ).fetchall()
                for event, payload, trusted, managed_codex, managed_deepseek, reviewer_id in rows:
                    data = json.loads(payload)
                    if event == "qa.dispatched":
                        if "reviewed_attempt_id" not in data or data["reviewed_attempt_id"] == task["verified_attempt_id"]:
                            started, passed = True, False
                        continue
                    verification = data.get("model_verification", {})
                    reviewed = verification.get("reviewed_attempt_id")
                    if reviewed == task["verified_attempt_id"]:
                        authoritative = bool(candidate and verification.get("executor_family")
                                             == normalize_observed_model_family(candidate["model_id"])
                                             and verification.get("sha_matched") is True
                                             and verification.get("target_commit_sha") == task["verified_commit_sha"]) and (
                            (bool(trusted) and bool(data.get("writer")))
                            or (bool(managed_codex) and verification.get("managed_adapter") == "codex_cli_adapter")
                            or (bool(managed_deepseek) and verification.get("managed_adapter") == "deepseek_adapter")
                        )
                        if authoritative:
                            reviewer = self._conn.execute("SELECT * FROM attempts WHERE attempt_id=?",
                                                          (reviewer_id,)).fetchone()
                            authoritative = bool(
                                reviewer and reviewer["status"] == ("VERIFIED" if event == "qa.passed" else "FAILED")
                                and normalize_observed_model_family(reviewer["observed_model"])
                                == normalize_observed_model_family(verification.get("observed_model"))
                                and normalize_observed_model_family(reviewer["observed_model"])
                                != verification["executor_family"]
                            )
                            # A later correction/revocation of adapter observations cannot leave
                            # a previously successful verdict authorized for merge.
                            if authoritative and managed_codex:
                                authoritative = bool(self._matched_codex_params(self._conn, reviewer) and
                                    self._current_stop_proof(self._conn, reviewer, adapter="codex_cli_adapter"))
                            elif authoritative and managed_deepseek:
                                authoritative = bool(self._matched_deepseek_params(self._conn, reviewer) and
                                    self._current_stop_proof(self._conn, reviewer, adapter="deepseek_harness_adapter"))
                            if authoritative and candidate["pool_id"] == "work_codex":
                                authoritative = self._matched_codex_params(self._conn, candidate)
                            elif authoritative and candidate["pool_id"] == "deepseek":
                                authoritative = self._matched_deepseek_params(self._conn, candidate)
                        rejected |= event == "qa.failed" and authoritative
                        passed |= event == "qa.passed" and authoritative
        return {"executor": executor, "rejected": rejected, "passed": passed, "started": started}

    def _recover_dispatch_tx(self, conn, existing, intent: DispatchIntent) -> dict[str, Any]:
        # A replay can omit the old preview, but must never substitute a different one.
        event = conn.execute(
            "SELECT event_type, payload_summary FROM events WHERE attempt_id=? AND dispatch_id=? "
            "AND event_type IN ('attempt.dispatched','qa.dispatched') ORDER BY seq LIMIT 1",
            (existing["attempt_id"], existing["dispatch_id"]),
        ).fetchone()
        payload = json.loads(event["payload_summary"]) if event else {}
        if (not event or existing["request_hash"] != intent.request_hash
                or (intent.selection_hash and intent.selection_hash != payload.get("selection_hash"))):
            raise EngineError(409, "IDEMPOTENCY_CONFLICT", "派单编号已用于不同请求，请核对原执行记录")
        replay = {"outcome": "ALREADY_ACCEPTED", "attempt": self._attempt_dict(existing)}
        if event["event_type"] == "qa.dispatched":
            replay.update(dispatch_mode="qa_readonly", target_commit_sha=payload["target_commit_sha"])
        return replay

    def recover_dispatch(
        self, *, dispatch_id: str, intent: DispatchIntent, actor: str,
        leader_binding_id: str | None, leader_epoch: int | None,
    ) -> dict[str, Any] | None:
        """Look up a receipt before quota refresh or preview checks. Never start a runner."""
        if actor not in ("owner", "leader"):
            raise EngineError(403, "AUTH_FAILED", "无权查询派发回执")
        with self._tx() as conn:
            existing = conn.execute("SELECT * FROM attempts WHERE dispatch_id=?", (dispatch_id,)).fetchone()
            if existing is None:
                return None
            if actor == "leader":
                self._verify_leader_fencing_tx(
                    conn, binding_id=leader_binding_id, claimed_epoch=leader_epoch, now=self._now()
                )
            return self._recover_dispatch_tx(conn, existing, intent)

    def _open_readonly_session(self, conn, target, task, profile, effort, now, lease_seconds):
        """Allocate an L2 session with no writer token and no runner, inside dispatch's transaction."""
        if task["updated_at"] != target.revision:
            raise EngineError(409, "STALE_PREVIEW", "任务已更新，请先核对最新范围")
        if (task["lane"] != "L0_READONLY" or task["task_kind"] not in ("", "repo_scan")
                or task["preapproved_reviewer_model"] or task["max_auto_reworks"]
                or profile.pool != "gemini" or profile.client_app != "antigravity"
                or "repo_scan" not in profile.allowed_task_types):
            raise EngineError(403, "READONLY_REQUIRED", "MCP 领取只支持已开放的仓库只读检查，不可写入或复核")
        binding = conn.execute(
            "SELECT * FROM cockpit_mcp_bindings WHERE binding_id=? AND client_app=? AND model_id=? "
            "AND status='ACTIVE' AND (expires_at IS NULL OR expires_at>?)",
            (target.binding_id, profile.client_app, profile.model_id, now + lease_seconds),
        ).fetchone()
        if not binding:
            raise EngineError(403, "SESSION_MISMATCH", "凭据不匹配或将在任务租约内到期，需重新核对目标")
        if conn.execute(
            "SELECT 1 FROM sessions s JOIN attempts a ON a.session_id=s.session_id "
            "JOIN tasks t ON t.active_attempt_id=a.attempt_id WHERE s.mcp_binding_id=? OR "
            "(s.adapter_id=? AND s.external_session_ref=?) LIMIT 1",
            (target.binding_id, profile.client_app + "-mcp", binding["session_id"]),
        ).fetchone():
            raise EngineError(409, "SESSION_BUSY", "该成员仍有未结束的执行")
        sid = uuid4().hex
        stamp = _iso_from_ts(now)
        conn.execute(
            "INSERT INTO sessions(session_id,adapter_id,external_session_ref,status,trust_level,"
            "requested_model,requested_effort,verification_basis,token_expires_at,created_at,updated_at,"
            "mcp_binding_id,mcp_member_id) VALUES(?,?,?,'ACTIVE','L2',?,?,'mcp:readonly',?,?,?,?,?)",
            (sid, profile.client_app + "-mcp", binding["session_id"], profile.model_id, effort,
             binding["expires_at"], stamp, stamp, target.binding_id, target.member_id),
        )
        self._append_event(
            conn, event_type="session.bound", source="mcp:readonly", session_id=sid, task_id=task["task_id"],
            payload_summary={"member_id": target.member_id, "binding_id": target.binding_id,
                             "trust_level": "L2", "requested_model": profile.model_id},
        )
        return sid

    def my_readonly_assignments(self, binding_id: str) -> list[dict[str, Any]]:
        """Read-only retrieval does not acknowledge, execute or extend a lease."""
        with self._lock:
            now = self._now()
            attempts = self._conn.execute(
                "SELECT a.* FROM attempts a JOIN sessions s ON s.session_id=a.session_id "
                "JOIN tasks t ON t.active_attempt_id=a.attempt_id AND t.task_id=a.task_id "
                "WHERE s.mcp_binding_id=? AND a.client_entrypoint='mcp_readonly' ORDER BY a.created_at",
                (binding_id,),
            ).fetchall()
            result = []
            for att in attempts:
                sess = self.get_session(att["session_id"])
                self._check_mcp_session(self._conn, sess, binding_id, att["model_id"], now)
                result.append({
                    "task": self.get_task(att["task_id"]), "attempt": self._attempt_dict(att),
                    "member_id": sess["mcp_member_id"],
                    "stop_required": bool(att["cancel_requested"] or att["status"] == "RECONCILING"
                                          or (att["lease_expires_at"] or 0) <= now),
                })
        return result

    def dispatch_attempt(
        self,
        *,
        actor: str,
        task_id: str,
        dispatch_id: str,
        model: str = "gemini-neon",
        effort: str | None = None,
        workspace_path: str | None = None,
        lease_seconds: float = 300.0,
        override_id: str | None = None,
        session_id: str | None = None,
        client_entrypoint: str = "",
        rework_from: str | None = None,
        task_kind: str | None = None,
        leader_binding_id: str | None = None,
        leader_epoch: int | None = None,
        readonly_target: ReadonlyTarget | None = None,
        http_intent: DispatchIntent | None = None,
    ) -> dict[str, Any]:
        if actor not in ("owner", "leader", "scheduler"):
            self._audit_rejection(code="AUTH_FAILED", detail="unauthorized dispatcher", source=actor, task_id=task_id, dispatch_id=dispatch_id)
            raise EngineError(403, "AUTH_FAILED", "无权派单")
        clean_dispatch_id = _clean_text(dispatch_id, "dispatch_id", max_len=128)
        if lease_seconds <= 0:
            raise EngineError(422, "INVALID_REQUEST", "lease_seconds must be positive")

        try:
            profile, resolved_effort = self.profiles.resolve_for_dispatch(model, effort)
        except ValueError as exc:
            msg = str(exc)
            code = msg.split(":", 1)[0]
            status = 403 if code in ("MODEL_PAUSED", "ROUTE_NOT_ENABLED_IN_STAGE_1", "EFFORT_ABOVE_CEILING") else 422
            self._audit_rejection(code=code, detail=msg, source=actor, task_id=task_id, dispatch_id=clean_dispatch_id)
            raise EngineError(status, code, msg) from exc

        clean_entrypoint = _clean_text(client_entrypoint, "client_entrypoint", required=False, max_len=64)
        if readonly_target and (clean_entrypoint or session_id or workspace_path or override_id or rework_from
                                or not http_intent or actor == "scheduler"):
            raise EngineError(403, "READONLY_REQUIRED", "只读领取不可指定执行入口、工作区、覆盖凭证或自动返工")
        if clean_entrypoint:
            req_caps: tuple[str, ...] = ("active_wake", "select_model")
            if effort is not None and effort.strip():
                req_caps = (*req_caps, "select_effort")
            try:
                validate_client_entrypoint(
                    clean_entrypoint,
                    required_capabilities=req_caps,
                    model_id=profile.model_id,
                    effort=resolved_effort if (effort is not None and effort.strip()) else None,
                )
            except ValueError as exc:
                msg = str(exc)
                code = msg.split(":", 1)[0]
                status = 403 if code == "CAPABILITY_UNSUPPORTED" else 422
                self._audit_rejection(code=code, detail=msg, source=actor, task_id=task_id, dispatch_id=clean_dispatch_id)
                raise EngineError(status, code, msg) from exc

        if profile.client_app == "chatgpt":
            if clean_entrypoint != "codex_cli_exec":
                raise EngineError(403, "QUOTA_NOT_GOVERNED", "普通 ChatGPT 对话没有受控额度池")
            profile = replace(profile, pool="work_codex")

        req_hash = http_intent.request_hash if http_intent else _canonical_hash(
            {
                "task_id": task_id,
                "model_id": profile.model_id,
                "effort": resolved_effort,
                "workspace_path": workspace_path or "",
                "client_entrypoint": clean_entrypoint,
                **({"session_id": session_id} if profile.pool == "deepseek" and session_id else {}),
            }
        )

        if (self.quota_observations_path is not None and self.collector_secret is not None
                and (self.require_attested_quota or profile.pool in ("gemini", "deepseek"))):
            if self.direct_rows is not None or self.quota_observations_path.is_file():
                self.sync_pool_from_observations(profile.pool)

        reject_info: tuple[int, str, str] | None = None
        now = self._now()
        now_iso = _iso_from_ts(now)
        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            if actor == "leader":
                self._verify_leader_fencing_tx(
                    conn, binding_id=leader_binding_id, claimed_epoch=leader_epoch, now=now
                )
            # 1. Dispatch idempotency check (persisted before external side-effects)
            existing = conn.execute("SELECT * FROM attempts WHERE dispatch_id=?", (clean_dispatch_id,)).fetchone()
            if existing is not None:
                if http_intent:
                    return self._recover_dispatch_tx(conn, existing, http_intent)
                if existing["request_hash"] == req_hash:
                    return {"outcome": "ALREADY_ACCEPTED", "attempt": self._attempt_dict(existing)}
                reject_info = (409, "IDEMPOTENCY_CONFLICT", "dispatch_id reused with different payload")
            else:
                # Re-verify current model status & effort ceiling atomically inside transaction lock (TOCTOU guard)
                cur_prof = self.profiles.get(profile.model_id)
                cur_ceil = (cur_prof.max_effort_ceiling or "").strip().lower() if cur_prof else ""
                if cur_prof is None or cur_prof.status != "ACTIVE":
                    reject_info = (403, "MODEL_PAUSED", f"model {profile.model_id} is paused")
                elif cur_ceil and effort_rank(resolved_effort) > effort_rank(cur_ceil):
                    reject_info = (
                        403,
                        "EFFORT_ABOVE_CEILING",
                        f"effort {resolved_effort} exceeds ceiling {cur_ceil} for {profile.model_id}",
                    )
            if reject_info is None and existing is None:
                task_row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if task_row is None:
                    reject_info = (404, "NOT_FOUND", f"task not found: {task_id}")
                elif task_row["status"] != "OPEN":
                    reject_info = (409, "TASK_NOT_OPEN", f"task status is {task_row['status']}, cannot dispatch")
                elif self.review_constraints(task_row)["executor"] not in (None, profile.model_id):
                    reject_info = (409, "REWORK_EXECUTOR_MISMATCH", "rework must return to the original executor")
                elif rework_from and (
                    actor != "scheduler" or override_id or self._last_return(conn, task_id).get("review_attempt_id") != rework_from
                    or conn.execute(
                        "SELECT 1 FROM events WHERE task_id=? AND event_type='attempt.dispatched' "
                        "AND seq>(SELECT MAX(seq) FROM events WHERE task_id=? AND event_type='task.reopened')",
                        (task_id, task_id),
                    ).fetchone()
                ):
                    reject_info = (409, "STALE_REWORK", "已有新执行或退回已过期")
                elif int(task_row["dispatch_frozen"]) == 1:
                    reject_info = (409, "DISPATCH_FROZEN", task_row["freeze_reason"] or "historical task dispatch is frozen")
                elif task_row["active_attempt_id"] is not None:
                    reject_info = (409, "ATTEMPT_IN_FLIGHT", "task already has an active or reconciling attempt")
                else:
                    pool = self._effective_pool_state(conn, profile.pool, now)
                    eff_avail = pool["effective_availability"]
                    used_override_id: str | None = None

                    if eff_avail == "COOLDOWN":
                        reject_info = (409, "QUOTA_COOLDOWN", f"pool {profile.pool} is in COOLDOWN")
                    elif eff_avail == "EXHAUSTED":
                        reject_info = (409, "QUOTA_EXHAUSTED", f"pool {profile.pool} is EXHAUSTED")
                    elif eff_avail == "UNKNOWN":
                        if self.require_attested_quota or not override_id:
                            code = "QUOTA_EXPIRED" if pool["expired"] else "QUOTA_UNKNOWN"
                            detail = "fresh verified quota required" if self.require_attested_quota else "Owner audit override required"
                            reject_info = (403, code, f"pool {profile.pool} is {code}; {detail}")
                        else:
                            ov = conn.execute(
                                "SELECT * FROM audit_overrides WHERE override_id=?",
                                (override_id,),
                            ).fetchone()
                            if (
                                ov is None
                                or ov["consumed_at"] is not None
                                or ov["pool_id"] != profile.pool
                                or ov["task_id"] != task_id
                                or float(ov["expires_at"]) <= now
                            ):
                                reject_info = (403, "OVERRIDE_INVALID", "audit override missing, expired, mismatched, or already consumed")
                            else:
                                used_override_id = ov["override_id"]

                    if reject_info is None:
                        eff_slots = int(pool.get("effective_max_slots", pool["max_slots"]))
                        if pool["in_use_slots"] >= eff_slots:
                            code = "QUOTA_LOW_THROTTLED" if eff_avail == "LOW" else "SLOT_OCCUPIED"
                            reject_info = (
                                409,
                                code,
                                f"pool {profile.pool} concurrency slots full ({pool['in_use_slots']}/{eff_slots}, state={eff_avail})",
                            )
                        elif eff_avail == "LOW" and float(pool.get("low_min_interval_seconds") or 0.0) > 0.0:
                            min_iv = float(pool["low_min_interval_seconds"])
                            last_row = conn.execute(
                                "SELECT created_at FROM attempts WHERE pool_id=? ORDER BY created_at DESC LIMIT 1",
                                (profile.pool,),
                            ).fetchone()
                            if last_row is not None and last_row["created_at"]:
                                try:
                                    last_ts = datetime.fromisoformat(str(last_row["created_at"])).timestamp()
                                except ValueError:
                                    last_ts = 0.0
                                if last_ts > 0.0 and (now - last_ts) < min_iv:
                                    wait_s = round(min_iv - (now - last_ts), 1)
                                    reject_info = (
                                        429,
                                        "QUOTA_LOW_THROTTLED",
                                        f"pool {profile.pool} is LOW; rate-limited for {wait_s}s more (min_interval={min_iv}s)",
                                    )

                    if reject_info is None and session_id is not None:
                        srow = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
                        if srow is None or srow["status"] != "ACTIVE":
                            reject_info = (403, "SESSION_MISMATCH", "session missing or not ACTIVE")

                    if reject_info is None and session_id is not None:
                        self._check_dispatch_session(conn, srow, profile.model_id, now)
                    if reject_info is None:
                        if readonly_target:
                            session_id = self._open_readonly_session(
                                conn, readonly_target, task_row, profile, resolved_effort, now, lease_seconds,
                            )
                            clean_entrypoint = "mcp_readonly"
                        attempt_id = uuid4().hex
                        conn.execute(
                            """
                            INSERT INTO attempts(
                                attempt_id, task_id, session_id, dispatch_id, request_hash,
                                pool_id, model_id, effort, status, cancel_requested,
                                workspace_path, lease_expires_at, infra_heartbeat_at,
                                override_id, client_entrypoint, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', 0, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                attempt_id,
                                task_id,
                                session_id,
                                clean_dispatch_id,
                                req_hash,
                                profile.pool,
                                profile.model_id,
                                resolved_effort,
                                workspace_path,
                                now + float(lease_seconds),
                                now,
                                used_override_id,
                                clean_entrypoint,
                                now_iso,
                                now_iso,
                            ),
                        )
                        conn.execute(
                            "UPDATE tasks SET active_attempt_id=?, updated_at=? WHERE task_id=?",
                            (attempt_id, now_iso, task_id),
                        )
                        if used_override_id is not None:
                            conn.execute(
                                "UPDATE audit_overrides SET consumed_at=?, consumed_attempt_id=? WHERE override_id=?",
                                (now_iso, attempt_id, used_override_id),
                            )
                        self._append_event(
                            conn,
                            event_type="attempt.dispatched",
                            source=actor,
                            task_id=task_id,
                            attempt_id=attempt_id,
                            session_id=session_id,
                            dispatch_id=clean_dispatch_id,
                            payload_summary={
                                **({"selection_hash": http_intent.selection_hash} if http_intent else {}),
                                **({"mode": "mcp_readonly", "member_id": readonly_target.member_id,
                                    "mcp_binding_id": readonly_target.binding_id} if readonly_target else {}),
                                "task_kind": task_kind, "rework_from": rework_from,
                                "pool_id": profile.pool,
                                "model_id": profile.model_id,
                                "effort": resolved_effort,
                                "override_id": used_override_id,
                                "authorization_source": "audit_override" if used_override_id else "trusted_quota_snapshot",
                                "pool_availability": eff_avail,
                                "pool_source": pool.get("source"),
                                "pool_expires_at": pool.get("expires_at"),
                            },
                        )
                        created = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                        return {"outcome": "ACCEPTED", "attempt": self._attempt_dict(created)}

        status_code, err_code, err_detail = reject_info
        self._audit_rejection(code=err_code, detail=err_detail, source=actor, task_id=task_id, dispatch_id=clean_dispatch_id)
        raise EngineError(status_code, err_code, err_detail)

    def dispatch_qa_review(
        self,
        *,
        actor: str,
        task_id: str,
        dispatch_id: str,
        target_commit_sha: str | None = None,
        model: str = "gemini-hydrogen",
        effort: str | None = None,
        workspace_path: str | None = None,
        lease_seconds: float = 300.0,
        override_id: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        client_entrypoint: str = "",
        leader_binding_id: str | None = None,
        leader_epoch: int | None = None,
        http_intent: DispatchIntent | None = None,
    ) -> dict[str, Any]:
        """Dispatch a dedicated independent reviewer without falling back to the executor."""
        if actor not in ("owner", "leader", "scheduler"):
            self._audit_rejection(code="AUTH_FAILED", detail="unauthorized QA dispatcher", source=actor, task_id=task_id, dispatch_id=dispatch_id)
            raise EngineError(403, "AUTH_FAILED", "无权派发独立 QA 复核")
        clean_dispatch_id = _clean_text(dispatch_id, "dispatch_id", max_len=128)
        if lease_seconds <= 0:
            raise EngineError(422, "INVALID_REQUEST", "lease_seconds must be positive")

        now = self._now()
        now_iso = _iso_from_ts(now)
        reject_info: tuple[int, str, str] | None = None
        original_executor_attempt_id: str | None = None
        original_executor_model: str | None = None
        original_executor_ext_ref: str | None = None

        with self._lock:
            t_pre = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if t_pre is not None and t_pre["verified_attempt_id"]:
                original_executor_attempt_id = t_pre["verified_attempt_id"]
                orig_att = self._conn.execute(
                    "SELECT model_id, session_id FROM attempts WHERE attempt_id=?",
                    (t_pre["verified_attempt_id"],),
                ).fetchone()
                if orig_att is not None:
                    original_executor_model = str(orig_att["model_id"])
                    if orig_att["session_id"]:
                        orig_sess = self._conn.execute(
                            "SELECT external_session_ref FROM sessions WHERE session_id=?",
                            (orig_att["session_id"],),
                        ).fetchone()
                        if orig_sess is not None:
                            original_executor_ext_ref = str(orig_sess["external_session_ref"] or "")

        try:
            profile, resolved_effort = self.profiles.resolve_for_qa_dispatch(
                model, effort, executor_model_id=original_executor_model
            )
        except ValueError as exc:
            msg = str(exc)
            code = msg.split(":", 1)[0]
            if code == "QA_REVIEWER_UNAVAILABLE":
                self._audit_rejection(code="QA_PAUSED", detail=f"{msg} (no fallback to executor)", source=actor, task_id=task_id, dispatch_id=clean_dispatch_id)
                raise EngineError(503, "QA_PAUSED", f"独立 QA 成员不可用，已暂停复核（禁止回退给原执行者）：{msg}") from exc
            status = 403 if code in ("MODEL_PAUSED", "QA_ROUTE_ONLY", "SELF_REVIEW_FORBIDDEN", "EFFORT_ABOVE_CEILING") else 422
            self._audit_rejection(code=code, detail=msg, source=actor, task_id=task_id, dispatch_id=clean_dispatch_id)
            raise EngineError(status, code, msg) from exc

        clean_conv = (conversation_id or "").strip()
        if clean_conv and original_executor_ext_ref and clean_conv == original_executor_ext_ref:
            self._audit_rejection(
                code="SELF_REVIEW_FORBIDDEN",
                detail="QA conversation_id matches original executor session",
                source=actor,
                task_id=task_id,
                dispatch_id=clean_dispatch_id,
            )
            raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "独立 QA 必须使用独立会话，禁止复用原执行者会话")

        resolved_target_sha = _clean_text(target_commit_sha, "target_commit_sha", required=False, max_len=64)
        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            if actor == "leader":
                self._verify_leader_fencing_tx(
                    conn, binding_id=leader_binding_id, claimed_epoch=leader_epoch, now=now
                )
            existing = conn.execute("SELECT * FROM attempts WHERE dispatch_id=?", (clean_dispatch_id,)).fetchone()
            task_row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task_row is None:
                reject_info = (404, "NOT_FOUND", f"task not found: {task_id}")
            else:
                effective_sha = resolved_target_sha or str(task_row["verified_commit_sha"] or "").strip() or str(task_row["base_sha"] or "").strip()
                req_hash = http_intent.request_hash if http_intent else _canonical_hash(
                    {
                        "mode": "qa_readonly",
                        "task_id": task_id,
                        "target_commit_sha": effective_sha,
                        "model_id": profile.model_id,
                        "effort": resolved_effort,
                        "workspace_path": workspace_path or "",
                    }
                )
                if existing is not None:
                    if http_intent:
                        return self._recover_dispatch_tx(conn, existing, http_intent)
                    if existing["request_hash"] == req_hash:
                        return {
                            "outcome": "ALREADY_ACCEPTED",
                            "dispatch_mode": "qa_readonly",
                            "target_commit_sha": effective_sha,
                            "attempt": self._attempt_dict(existing),
                        }
                    reject_info = (409, "IDEMPOTENCY_CONFLICT", "dispatch_id reused with different payload")
                elif original_executor_attempt_id != task_row["verified_attempt_id"]:
                    reject_info = (409, "QA_BINDING_STALE", "verified candidate changed before QA was admitted")
                elif (cur_qa_prof := self.profiles.get(profile.model_id)) is None or cur_qa_prof.status != "ACTIVE":
                    reject_info = (403, "MODEL_PAUSED", f"QA model {profile.model_id} is paused")
                elif (cur_qa_ceil := (cur_qa_prof.max_effort_ceiling or "").strip().lower()) and (
                    effort_rank(resolved_effort) > effort_rank(cur_qa_ceil)
                ):
                    reject_info = (
                        403,
                        "EFFORT_ABOVE_CEILING",
                        f"QA effort {resolved_effort} exceeds ceiling {cur_qa_ceil} for {profile.model_id}",
                    )
                elif not effective_sha:
                    reject_info = (422, "INVALID_REQUEST", "QA review requires target_commit_sha (or task verified_commit_sha/base_sha)")
                elif task_row["verified_attempt_id"] and effective_sha != task_row["verified_commit_sha"]:
                    reject_info = (409, "QA_SHA_MISMATCH", "review must target the current verified SHA")
                elif (review := self.review_constraints(task_row))["rejected"]:
                    reject_info = (409, "QA_REJECTED", "this SHA was rejected; return it for rework")
                elif not task_row["verified_attempt_id"] and review["executor"]:
                    reject_info = (409, "REWORK_REQUIRED", "rework requires a new verified candidate before review")
                elif task_row["status"] not in ("OPEN", "VERIFIED"):
                    reject_info = (409, "INVALID_STATE", f"task status is {task_row['status']}, cannot run QA review")
                elif int(task_row["dispatch_frozen"]) == 1:
                    reject_info = (409, "DISPATCH_FROZEN", task_row["freeze_reason"] or "task dispatch is frozen")
                elif task_row["active_attempt_id"] is not None:
                    reject_info = (409, "ATTEMPT_IN_FLIGHT", "task already has an active attempt")
                else:
                    pool = self._effective_pool_state(conn, profile.pool, now)
                    eff_avail = pool["effective_availability"]
                    used_override_id: str | None = None

                    if eff_avail == "COOLDOWN":
                        reject_info = (409, "QUOTA_COOLDOWN", f"pool {profile.pool} is in COOLDOWN")
                    elif eff_avail == "EXHAUSTED":
                        reject_info = (409, "QUOTA_EXHAUSTED", f"pool {profile.pool} is EXHAUSTED")
                    elif eff_avail == "UNKNOWN":
                        if self.require_attested_quota or not override_id:
                            code = "QUOTA_EXPIRED" if pool["expired"] else "QUOTA_UNKNOWN"
                            detail = "fresh verified quota required" if self.require_attested_quota else "Owner audit override required"
                            reject_info = (403, code, f"pool {profile.pool} is {code}; {detail}")
                        else:
                            ov = conn.execute(
                                "SELECT * FROM audit_overrides WHERE override_id=?",
                                (override_id,),
                            ).fetchone()
                            if (
                                ov is None
                                or ov["consumed_at"] is not None
                                or ov["pool_id"] != profile.pool
                                or ov["task_id"] != task_id
                                or float(ov["expires_at"]) <= now
                            ):
                                reject_info = (403, "OVERRIDE_INVALID", "audit override missing, expired, mismatched, or already consumed")
                            else:
                                used_override_id = ov["override_id"]

                    if reject_info is None and pool["in_use_slots"] >= pool["max_slots"]:
                        reject_info = (
                            409,
                            "SLOT_OCCUPIED",
                            f"pool {profile.pool} concurrency slots full ({pool['in_use_slots']}/{pool['max_slots']})",
                        )

                    if reject_info is None and session_id is not None:
                        srow = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
                        if srow is None or srow["status"] != "ACTIVE":
                            reject_info = (403, "SESSION_MISMATCH", "session missing or not ACTIVE")
                        elif str(srow["requested_model"]).strip().lower() != profile.model_id:
                            reject_info = (403, "SESSION_MISMATCH", f"QA session must be bound to {profile.model_id}, not {srow['requested_model']}")
                        elif original_executor_ext_ref and str(srow["external_session_ref"] or "") == original_executor_ext_ref:
                            reject_info = (403, "SELF_REVIEW_FORBIDDEN", "QA session cannot share conversation with original executor")

                    if reject_info is None and session_id is not None:
                        self._check_dispatch_session(conn, srow, profile.model_id, now)
                    if reject_info is None:
                        attempt_id = uuid4().hex
                        conn.execute(
                            """
                            INSERT INTO attempts(
                                attempt_id, task_id, session_id, dispatch_id, request_hash,
                                pool_id, model_id, effort, status, cancel_requested,
                                workspace_path, lease_expires_at, infra_heartbeat_at,
                                commit_sha, override_id, created_at, updated_at, client_entrypoint
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                attempt_id,
                                task_id,
                                session_id,
                                clean_dispatch_id,
                                req_hash,
                                profile.pool,
                                profile.model_id,
                                resolved_effort,
                                workspace_path,
                                now + float(lease_seconds),
                                now,
                                effective_sha,
                                used_override_id,
                                now_iso,
                                now_iso,
                                "codex_cli_exec"
                                if profile.pool == "work_codex"
                                else (
                                    (client_entrypoint.strip() or "deepseek_harness_headless")
                                    if profile.pool == "deepseek"
                                    else ""
                                ),
                            ),
                        )
                        conn.execute(
                            "UPDATE tasks SET active_attempt_id=?, updated_at=? WHERE task_id=?",
                            (attempt_id, now_iso, task_id),
                        )
                        if used_override_id is not None:
                            conn.execute(
                                "UPDATE audit_overrides SET consumed_at=?, consumed_attempt_id=? WHERE override_id=?",
                                (now_iso, attempt_id, used_override_id),
                            )
                        self._append_event(
                            conn,
                            event_type="qa.dispatched",
                            source=actor,
                            task_id=task_id,
                            attempt_id=attempt_id,
                            session_id=session_id,
                            dispatch_id=clean_dispatch_id,
                            payload_summary={
                                **({"selection_hash": http_intent.selection_hash} if http_intent else {}),
                                "mode": "qa_readonly",
                                "pool_id": profile.pool,
                                "model_id": profile.model_id,
                                "effort": resolved_effort,
                                "target_commit_sha": effective_sha,
                                "reviewed_attempt_id": task_row["verified_attempt_id"],
                                "original_executor_model": original_executor_model,
                                "override_id": used_override_id,
                            },
                        )
                        created = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                        return {
                            "outcome": "ACCEPTED",
                            "dispatch_mode": "qa_readonly",
                            "target_commit_sha": effective_sha,
                            "attempt": self._attempt_dict(created),
                        }

        status_code, err_code, err_detail = reject_info
        self._audit_rejection(code=err_code, detail=err_detail, source=actor, task_id=task_id, dispatch_id=clean_dispatch_id)
        raise EngineError(status_code, err_code, err_detail)

    def pause_qa_review(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        reason: str,
        source: str = "orchestrator",
    ) -> dict[str, Any]:
        """Pause an independent QA attempt when Hydrogen is unavailable (NEVER fall back to Neon)."""
        clean_reason = _clean_text(reason, "reason", max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "QA attempt/dispatch_id not found")
            if att["status"] not in TERMINAL_ATTEMPT_STATUSES:
                conn.execute(
                    "UPDATE attempts SET status='CANCELLED', failure_reason=?, updated_at=? WHERE attempt_id=?",
                    (f"QA_PAUSED: {clean_reason}", now_iso, attempt_id),
                )
                conn.execute(
                    "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                    (now_iso, att["task_id"], attempt_id),
                )
            self._append_event(
                conn,
                event_type="qa.paused",
                source=source,
                task_id=att["task_id"],
                attempt_id=attempt_id,
                session_id=att["session_id"],
                dispatch_id=dispatch_id,
                payload_summary={
                    "reason": clean_reason,
                    "reviewer_model": att["model_id"],
                    "fallback_to_neon": False,
                },
            )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt_dict(updated)

    def _writer_binding(self, conn, att):
        if not att or not att["session_id"]:
            return None
        return conn.execute(
            "SELECT s.* FROM sessions s JOIN events e ON e.session_id=s.session_id "
            "WHERE s.session_id=? AND e.task_id=? AND e.attempt_id=? AND e.dispatch_id=? "
            "AND e.event_type='bridge.writer_bound' AND e.source=s.adapter_id",
            (att["session_id"], att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()

    @staticmethod
    def _writer_identity(session):
        return {"member": session["verified_model"], "client": session["adapter_id"],
                "session_id": session["session_id"]}

    def _authenticate_writer(self, conn, att, task_id, session_id, token, submitted):
        """Only a private dispatch credential, never a role, model hint or pre-upgrade token."""
        sess = self._writer_binding(conn, att)
        if (not token or not sess or not session_id or sess["session_id"] != session_id
                or task_id != att["task_id"] or sess["adapter_id"] != "antigravity-8766"
                or sess["trust_level"] != "L3" or sess["verified_model"] != att["model_id"]
                or sess["verified_effort"] != att["effort"] or sess["status"] != "ACTIVE"
                or (sess["token_expires_at"] or 0) <= self._now()
                or not secrets.compare_digest(sess["session_token_hash"] or "",
                                              hashlib.sha256(token.encode()).hexdigest())):
            raise EngineError(401, "AUTH_FAILED", "有效的本次派单专用会话凭据是必需的")
        if token in json.dumps(submitted, ensure_ascii=False):
            raise EngineError(422, "INVALID_REQUEST", "回报内容不得包含会话凭据")
        return self._writer_identity(sess)

    def _require_live_writer(self, conn, att, *, cancelling=False):
        current = conn.execute("SELECT active_attempt_id FROM tasks WHERE task_id=?", (att["task_id"],)).fetchone()
        if (not current or current[0] != att["attempt_id"] or att["status"] != "RUNNING"
                or (att["lease_expires_at"] or 0) <= self._now()
                or (att["cancel_requested"] and not cancelling)):
            raise EngineError(409, "INVALID_STATE", "非当前执行、租约过期、取消中或结果不明，请先核对")

    def _claim_writer(self, conn, att, sess, grant):
        # Within attach_attempt_session's transaction. The first claim wins even after a restart.
        task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (att["task_id"],)).fetchone()
        qa = bool(conn.execute("SELECT 1 FROM events WHERE attempt_id=? AND event_type='qa.dispatched'",
                               (att["attempt_id"],)).fetchone())
        if (att["status"] != "DISPATCHING" or task["active_attempt_id"] != att["attempt_id"]
                or att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now()
                or task["dispatch_frozen"] or sess["session_token_hash"] is not None
                or (sess["token_expires_at"] or 0) <= self._now() or sess["trust_level"] != "L3"
                or sess["adapter_id"] != "antigravity-8766" or att["pool_id"] != "gemini"
                or att["client_entrypoint"] not in ("", "antigravity_agentapi")
                or not att["model_id"] == sess["verified_model"] == grant["model"]
                or not att["effort"] == sess["verified_effort"] == grant["effort"]
                or (att["workspace_path"] or "") != grant["workspace"] or qa != grant["qa"]
                or grant["objective"] != task["objective"] or grant["base"] != (task["base_sha"] or "")
                or (att["commit_sha"] or "") != grant["sha"]):
            raise EngineError(403, "SESSION_MISMATCH", "执行会话与服务端派单不一致或已使用")
        if task["repo_ref"]:
            prepared = conn.execute(
                "SELECT payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                "AND event_type='attempt.worktree_prepared' AND source='worktree_manager' ORDER BY seq DESC LIMIT 1",
                (att["task_id"], att["attempt_id"], att["dispatch_id"]),
            ).fetchone()
            checkout = json.loads(prepared[0]) if prepared else {}
            if (not att["workspace_path"] or checkout.get("workspace_path") != att["workspace_path"]
                    or (qa and checkout.get("base_sha") != grant["sha"])):
                raise EngineError(409, "WORKTREE_MISMATCH", "派单需要服务端准备的匹配工作区")
        if qa and task["verified_attempt_id"]:
            dev = self._writer_binding(conn, self.get_attempt(task["verified_attempt_id"]))
            if (not dev or task["verified_commit_sha"] != grant["sha"]
                    or dev["verified_model"] == sess["verified_model"]
                    or dev["external_session_ref"] == sess["external_session_ref"]):
                raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "缺少独立复核会话")
        elif not qa and self.review_constraints(task)["executor"]:
            old = self._last_return(conn, task["task_id"])
            original = self._writer_binding(conn, self.get_attempt(old["invalidated_attempt_id"]))
            if (not original or original["verified_model"] != sess["verified_model"]
                    or original["external_session_ref"] != sess["external_session_ref"]
                    or original["status"] != "ACTIVE" or (original["token_expires_at"] or 0) <= self._now()):
                raise EngineError(403, "REWORK_EXECUTOR_MISMATCH", "退回必须使用原成员和有效原会话")
        if not att["override_id"] or self.require_attested_quota:
            pool = self._effective_pool_state(conn, att["pool_id"], self._now())
            if (pool["effective_availability"] not in ("AVAILABLE", "LOW")
                    or pool["in_use_slots"] > pool["effective_max_slots"]):
                raise EngineError(403, "QUOTA_NOT_READY", "执行前复查额度未通过")
        conn.execute("UPDATE sessions SET session_token_hash=? WHERE session_id=?",
                     (grant["digest"], sess["session_id"]))
        self._append_event(conn, event_type="bridge.writer_bound", source=sess["adapter_id"],
                           task_id=att["task_id"], attempt_id=att["attempt_id"], session_id=sess["session_id"],
                           dispatch_id=att["dispatch_id"], payload_summary=self._writer_identity(sess))

    def attach_attempt_session(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        session_id: str,
        source: str = "bridge",
        bridge_grant: dict | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        now_iso = _iso_from_ts(now)
        reject_info: tuple[int, str, str] | None = None
        with self._tx() as conn:
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?", (attempt_id, dispatch_id)).fetchone()
            if att is None:
                reject_info = (404, "NOT_FOUND", "attempt/dispatch_id not found")
            else:
                sess = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
                if sess is None or sess["status"] != "ACTIVE":
                    reject_info = (403, "SESSION_MISMATCH", "session not found or not ACTIVE")
                elif att["client_entrypoint"] == "mcp_readonly" or sess["mcp_member_id"] is not None:
                    reject_info = (403, "SESSION_MISMATCH", "MCP 只读领取不可改绑会话")
                elif att["session_id"] is not None and att["session_id"] != session_id:
                    reject_info = (403, "SESSION_MISMATCH", "attempt already bound to a different session")
                else:
                    if bridge_grant is not None:
                        self._claim_writer(conn, att, sess, bridge_grant)
                    next_status = "RUNNING" if att["status"] == "DISPATCHING" else att["status"]
                    conn.execute(
                        "UPDATE attempts SET session_id=?, status=?, infra_heartbeat_at=?, updated_at=? WHERE attempt_id=?",
                        (session_id, next_status, now, now_iso, attempt_id),
                    )
                    self._append_event(
                        conn,
                        event_type="attempt.session_attached",
                        source=source,
                        task_id=att["task_id"],
                        attempt_id=attempt_id,
                        session_id=session_id,
                        dispatch_id=dispatch_id,
                        payload_summary={"status": next_status, "trust_level": sess["trust_level"]},
                    )
                    updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                    return self._attempt_dict(updated)
        st, cd, dt = reject_info
        self._audit_rejection(code=cd, detail=dt, source=source, attempt_id=attempt_id, session_id=session_id, dispatch_id=dispatch_id)
        raise EngineError(st, cd, dt)

    def set_attempt_workspace(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        workspace_path: str,
        base_sha: str = "",
        source: str = "worktree_manager",
    ) -> dict[str, Any]:
        """Persist the isolated detached Worktree path onto an active attempt and emit audit event."""
        clean_path = _clean_text(workspace_path, "workspace_path", max_len=500)
        repo_git_dir = WorktreeManager.prepared_repository(clean_path) if source == "worktree_manager" else None
        now_iso = self._now_iso()
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt/dispatch_id not found")
            conn.execute(
                "UPDATE attempts SET workspace_path=?, updated_at=? WHERE attempt_id=?",
                (clean_path, now_iso, attempt_id),
            )
            self._append_event(
                conn,
                event_type="attempt.worktree_prepared",
                source=source,
                task_id=att["task_id"],
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                payload_summary={"workspace_path": clean_path, "base_sha": base_sha, "repo_git_dir": repo_git_dir},
            )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt_dict(updated)

    def toggle_model_enabled(
        self,
        *,
        actor: str,
        model_id: str,
        enabled: bool | None = None,
        effort: str | None = None,
        tier: str | None = None,
        max_effort_ceiling: str | None = None,
    ) -> dict[str, Any]:
        """Enable/pause a model or update default_effort, tier, or max_effort_ceiling at runtime."""
        clean_actor = _clean_text(actor, "actor", max_len=64)
        has_effort = effort is not None and bool(effort.strip())
        has_tier = tier is not None and bool(tier.strip())
        has_ceiling = max_effort_ceiling is not None
        if enabled is None and not has_effort and not has_tier and not has_ceiling:
            raise EngineError(422, "INVALID_REQUEST", "至少需要提供 enabled、effort、tier 或 max_effort_ceiling 其中一项")
        with self._lock:
            prof = self.profiles.get(model_id)
            if prof is None:
                raise EngineError(404, "MODEL_UNKNOWN", f"未知模型：{model_id}")
            canonical_id = prof.model_id
            prev_status = prof.status
            prev_effort = prof.default_effort
            prev_tier = prof.tier
            prev_ceiling = prof.max_effort_ceiling
            updated_reg = self.profiles
            if enabled is not None:
                updated_reg = updated_reg.with_model_enabled(canonical_id, bool(enabled))
            if has_tier:
                try:
                    updated_reg = updated_reg.with_model_tier(canonical_id, str(tier))
                except ValueError as exc:
                    raise EngineError(422, "INVALID_TIER", f"不支持的角色分层：{tier!r}") from exc
            if has_ceiling:
                clean_ceil = str(max_effort_ceiling).strip().lower() or None
                try:
                    updated_reg = updated_reg.with_model_effort_ceiling(canonical_id, clean_ceil)
                except ValueError as exc:
                    raise EngineError(
                        422, "UNSUPPORTED_EFFORT", f"模型 {canonical_id} 不支持封顶档位 {max_effort_ceiling!r}"
                    ) from exc
            if has_effort:
                try:
                    updated_reg = updated_reg.with_model_effort(canonical_id, str(effort))
                except ValueError as exc:
                    raise EngineError(422, "UNSUPPORTED_EFFORT", f"模型 {canonical_id} 不支持档位 {effort!r}") from exc
            self.profiles = updated_reg
            new_prof = self.profiles.get(canonical_id)
            assert new_prof is not None
            new_enabled = new_prof.status == "ACTIVE"
            if self._toggles_path is not None:
                existing: dict[str, Any] = {}
                if self._toggles_path.is_file():
                    try:
                        loaded = json.loads(self._toggles_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            existing = dict(loaded)
                    except Exception:
                        existing = {}
                prev_entry = existing.get(canonical_id)
                entry_obj: dict[str, Any] = (
                    dict(prev_entry)
                    if isinstance(prev_entry, dict)
                    else ({"enabled": prev_entry} if isinstance(prev_entry, bool) else {})
                )
                if enabled is not None:
                    entry_obj["enabled"] = bool(enabled)
                if has_tier:
                    entry_obj["tier"] = new_prof.tier
                if has_ceiling:
                    if new_prof.max_effort_ceiling:
                        entry_obj["max_effort_ceiling"] = new_prof.max_effort_ceiling
                    else:
                        entry_obj.pop("max_effort_ceiling", None)
                if has_effort or new_prof.default_effort != prev_effort:
                    entry_obj["default_effort"] = new_prof.default_effort
                existing[canonical_id] = (
                    entry_obj["enabled"]
                    if set(entry_obj.keys()) == {"enabled"}
                    else entry_obj
                )
                tmp_path = self._toggles_path.with_suffix(".tmp")
                tmp_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                tmp_path.replace(self._toggles_path)
            with self._tx() as conn:
                self._append_event(
                    conn,
                    event_type="model.toggled",
                    source=clean_actor,
                    payload_summary={
                        "model_id": canonical_id,
                        "previous_status": prev_status,
                        "new_status": new_prof.status,
                        "previous_effort": prev_effort,
                        "new_effort": new_prof.default_effort,
                        "previous_tier": prev_tier,
                        "new_tier": new_prof.tier,
                        "previous_max_effort_ceiling": prev_ceiling,
                        "new_max_effort_ceiling": new_prof.max_effort_ceiling,
                        "enabled": new_enabled,
                    },
                )
            return {
                "model_id": canonical_id,
                "enabled": new_enabled,
                "status": new_prof.status,
                "default_effort": new_prof.default_effort,
                "tier": new_prof.tier,
                "max_effort_ceiling": new_prof.max_effort_ceiling,
                "profiles": {
                    "schema_version": self.profiles.schema_version,
                    "phase": self.profiles.phase,
                    "active_route_models": list(self.profiles.active_route_models),
                    "qa_route_models": list(self.profiles.qa_route_models),
                    "models": self.profiles.list_profiles(),
                },
            }

    @staticmethod
    def _finish_readonly(conn, att, clean_ev, now_iso):
        attempt_id = att["attempt_id"]
        conn.execute(
            """
            UPDATE attempts
            SET status='CANCELLED',
                failure_reason='readonly_completed_slot_released',
                evidence_ref=COALESCE(NULLIF(?, ''), evidence_ref),
                updated_at=?
            WHERE attempt_id=?
            """,
            (clean_ev, now_iso, attempt_id),
        )
        conn.execute(
            "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
            (now_iso, att["task_id"], attempt_id),
        )

    def release_readonly_attempt(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        evidence_ref: str = "",
        source: str = "codex_cli_adapter",
    ) -> dict[str, Any]:
        """Release concurrency slot after a completed read-only run without forging VERIFIED."""
        clean_source = _clean_text(source, "source", max_len=64)
        if clean_source not in TRUSTED_STOP_SOURCES:
            raise EngineError(403, "UNTRUSTED_SOURCE", f"source {clean_source} cannot release readonly attempt")
        clean_ev = _clean_text(evidence_ref, "evidence_ref", required=False, max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt/dispatch_id not found")
            if att["status"] in TERMINAL_ATTEMPT_STATUSES:
                return self._attempt_dict(att)
            self._finish_readonly(conn, att, clean_ev, now_iso)
            self._append_event(
                conn,
                event_type="attempt.readonly_completed",
                source=clean_source,
                task_id=att["task_id"],
                attempt_id=attempt_id,
                session_id=att["session_id"],
                payload_summary={
                    "dispatch_id": dispatch_id,
                    "evidence_ref": clean_ev,
                    "slot_released": True,
                },
            )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            return self._attempt_dict(updated)

    def fail_attempt(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        reason: str,
        source: str = "orchestrator",
    ) -> dict[str, Any]:
        """Fail an in-flight attempt (e.g. worktree or bridge dispatch error) and release its slot cleanly."""
        clean_reason = _clean_text(reason, "reason", max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt/dispatch_id not found")
            if att["status"] in ("FAILED", "CANCELLED", "VERIFIED"):
                return self._attempt_dict(att)
            conn.execute(
                "UPDATE attempts SET status='FAILED', failure_reason=?, updated_at=? WHERE attempt_id=?",
                (clean_reason, now_iso, attempt_id),
            )
            conn.execute(
                "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                (now_iso, att["task_id"], attempt_id),
            )
            self._append_event(
                conn,
                event_type="attempt.failed",
                source=source,
                task_id=att["task_id"],
                attempt_id=attempt_id,
                session_id=att["session_id"],
                dispatch_id=dispatch_id,
                payload_summary={"reason": clean_reason},
            )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt_dict(updated)

    def record_infra_heartbeat(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        extend_lease_seconds: float = 300.0,
        source: str = "bridge",
    ) -> dict[str, Any]:
        """Infrastructure keepalive (separate from model task progress)."""
        now = self._now()
        now_iso = _iso_from_ts(now)
        with self._tx() as conn:
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?", (attempt_id, dispatch_id)).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt not found")
            if att["status"] not in ("DISPATCHING", "RUNNING"):
                raise EngineError(409, "INVALID_STATE", f"cannot heartbeat attempt in status {att['status']}")
            conn.execute(
                "UPDATE attempts SET infra_heartbeat_at=?, lease_expires_at=?, updated_at=? WHERE attempt_id=?",
                (now, now + float(extend_lease_seconds), now_iso, attempt_id),
            )
            if att["session_id"]:
                conn.execute(
                    "UPDATE sessions SET last_heartbeat_at=?, updated_at=? WHERE session_id=?",
                    (now, now_iso, att["session_id"]),
                )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt_dict(updated)

    def ensure_codex_write_lease(
        self, *, task_id: str, attempt_id: str, dispatch_id: str, minimum_seconds: float,
    ) -> None:
        """Give an admitted write run enough lease for execution and host submission."""
        with self._tx() as conn:
            now = self._now()
            att = conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND attempt_id=? AND dispatch_id=?",
                (task_id, attempt_id, dispatch_id),
            ).fetchone()
            if (not att or att["status"] not in ("DISPATCHING", "RUNNING")
                    or att["cancel_requested"] or (att["lease_expires_at"] or 0) <= now):
                raise EngineError(409, "INVALID_STATE", "cancelled, expired or inactive execution cannot launch")
            minimum_expiry = now + minimum_seconds
            conn.execute(
                "UPDATE attempts SET lease_expires_at=?, updated_at=? WHERE attempt_id=? AND lease_expires_at < ?",
                (minimum_expiry, _iso_from_ts(now), attempt_id, minimum_expiry),
            )

    # ------------------------------------------------- Client Reports (Max SUBMITTED)

    @staticmethod
    def _matched_codex_params(conn, att) -> bool:
        evidence = conn.execute(
            "SELECT source,payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type='attempt.params_verified' ORDER BY seq DESC LIMIT 1",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()
        if (att["param_verification_status"] != "MATCHED" or not evidence
                or evidence["source"] != "codex_cli_adapter"):
            return False
        params = json.loads(evidence["payload_summary"])
        return (params.get("status") == "MATCHED" and params.get("observed_model") == att["observed_model"]
                and att["observed_model"] not in (None, "", "UNKNOWN"))

    def require_codex_write_submission(self, *, task_id: str, attempt_id: str, dispatch_id: str) -> None:
        """Check the managed execution before the host stages or commits its changes."""
        with self._lock:
            att = self._conn.execute(
                "SELECT a.* FROM attempts a JOIN tasks t ON t.task_id=a.task_id AND t.active_attempt_id=a.attempt_id "
                "WHERE a.task_id=? AND a.attempt_id=? AND a.dispatch_id=?",
                (task_id, attempt_id, dispatch_id),
            ).fetchone()
            if (not att or att["status"] not in ("DISPATCHING", "RUNNING", "RECONCILING")
                    or att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now()):
                raise EngineError(409, "INVALID_STATE", "cancelled, expired or inactive execution cannot submit")
            if not self._matched_codex_params(self._conn, att):
                raise EngineError(409, "EXECUTOR_EVIDENCE_MISMATCH", "managed Codex submission requires matched execution parameters")

    def submit_codex_worktree(
        self, *, task_id: str, attempt_id: str, dispatch_id: str, report_id: str,
        submit_fn: Callable[[], str], payload: dict[str, Any], evidence_ref: str,
    ) -> dict[str, Any]:
        """Serialize managed Git writes and their report with cancellation of this attempt."""
        with self._attempt_lock(attempt_id):
            self.require_codex_write_submission(task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id)
            sha = submit_fn()
            return self.receive_client_report(
                task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id, report_id=report_id,
                event_type="SUBMITTED", commit_sha=sha, payload=payload,
                evidence_ref=evidence_ref, source="codex_cli_adapter",
            )

    @staticmethod
    def _matched_deepseek_params(conn, att) -> bool:
        evidence = conn.execute(
            "SELECT source,payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type='attempt.params_verified' ORDER BY seq DESC LIMIT 1",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()
        if (att["param_verification_status"] != "MATCHED" or not evidence
                or evidence["source"] != "deepseek_harness_adapter"):
            return False
        params = json.loads(evidence["payload_summary"])
        return (params.get("status") == "MATCHED" and params.get("observed_model") == att["observed_model"]
                and att["observed_model"] not in (None, "", "UNKNOWN"))

    def require_deepseek_write_submission(self, *, task_id: str, attempt_id: str, dispatch_id: str) -> None:
        """Check managed DeepSeek write execution before the host stages or commits its changes."""
        with self._lock:
            att = self._conn.execute(
                "SELECT a.* FROM attempts a JOIN tasks t ON t.task_id=a.task_id AND t.active_attempt_id=a.attempt_id "
                "WHERE a.task_id=? AND a.attempt_id=? AND a.dispatch_id=?",
                (task_id, attempt_id, dispatch_id),
            ).fetchone()
            if (not att or att["status"] not in ("DISPATCHING", "RUNNING", "RECONCILING")
                    or att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now()):
                raise EngineError(409, "INVALID_STATE", "cancelled, expired or inactive execution cannot submit")
            if self._conn.execute(
                "SELECT 1 FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                "AND event_type='qa.dispatched' LIMIT 1",
                (task_id, attempt_id, dispatch_id),
            ).fetchone():
                raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "read-only QA cannot submit a candidate")
            if not self._matched_deepseek_params(self._conn, att):
                raise EngineError(409, "EXECUTOR_EVIDENCE_MISMATCH", "managed DeepSeek submission requires matched execution parameters")
            if not self._current_stop_proof(self._conn, att, adapter="deepseek_harness_adapter"):
                raise EngineError(409, "STOP_CONFIRMATION_REQUIRED", "managed DeepSeek submission requires confirmed process exit")

    def submit_deepseek_worktree(
        self, *, task_id: str, attempt_id: str, dispatch_id: str, report_id: str,
        submit_fn: Callable[[], str], payload: dict[str, Any], evidence_ref: str,
    ) -> dict[str, Any]:
        """Serialize managed DeepSeek Git writes and their report with cancellation of this attempt."""
        with self._attempt_lock(attempt_id):
            self.require_deepseek_write_submission(task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id)
            sha = submit_fn()
            return self.receive_client_report(
                task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id, report_id=report_id,
                event_type="SUBMITTED", commit_sha=sha, payload=payload,
                evidence_ref=evidence_ref, source="deepseek_adapter",
            )

    @staticmethod
    def _review_checkout_matches(conn, att, sha, worktree_manager) -> bool:
        prepared = conn.execute(
            "SELECT payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type='attempt.worktree_prepared' AND source='worktree_manager' ORDER BY seq DESC LIMIT 1",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()
        checkout = json.loads(prepared["payload_summary"]) if prepared else {}
        return bool(worktree_manager and checkout.get("repo_git_dir")
                    and checkout.get("workspace_path") == att["workspace_path"] and checkout.get("base_sha") == sha
                    and worktree_manager.review_matches(att["workspace_path"], sha, repo_git_dir=checkout["repo_git_dir"]))

    @staticmethod
    def _native_execution_ref(att):
        """Official adapter receipts identify the native session, independently of model aliases."""
        ref = str(att["param_evidence_ref"] or "").partition("#")[0]
        if ref.startswith(("codex-rollout://", "dsh-session://", "dsh-desktop://")):
            # Headless and desktop DeepSeek refer to the same native session namespace.
            return ref.replace("dsh-desktop://", "dsh-session://", 1)
        return ""

    def _qa_executor_evidence(self, conn, att, candidate, reviewer_family, brain_dir):
        """Determine the builder's *observed* model and require a distinct native execution.

        A model label at dispatch or a worker's self-reported parameters are not
        evidence of the builder's execution. Use the trusted adapter receipt or exact
        Antigravity dispatch transcript, not a sibling alias/account declaration.
        """
        reviewer_family = normalize_observed_model_family(reviewer_family)
        raw_family = normalize_observed_model_family(candidate["observed_model"])
        matched = False
        basis = ""
        if candidate["pool_id"] == "work_codex":
            matched = self._matched_codex_params(conn, candidate)
            basis = "codex_cli_adapter"
        elif candidate["pool_id"] == "deepseek":
            matched = self._matched_deepseek_params(conn, candidate)
            basis = "deepseek_harness_adapter"
        else:
            builder = self._writer_binding(conn, candidate)
            obs = inspect_dispatch_execution_model(
                brain_dir=brain_dir, conversation_id=str(builder["external_session_ref"] or ""),
                dispatch_id=candidate["dispatch_id"],
            ) if builder else {}
            families = {
                normalize_observed_model_family(parse_observed_antigravity_model(model)[0])
                for model in obs.get("observed_models", [])
            }
            if reviewer_family in families:
                raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "QA reviewer ran within the original builder dispatch")
            if len(families) == 1:
                raw_family = next(iter(families))
                matched = bool(obs.get("evidence_found"))
                basis = "antigravity_dispatch_transcript"
        if raw_family == reviewer_family:
            raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "QA reviewer ran the same model as the original executor")
        if not matched or raw_family == "UNKNOWN" or raw_family != normalize_observed_model_family(candidate["model_id"]):
            raise EngineError(409, "EXECUTOR_EVIDENCE_MISMATCH", "QA requires independently observed original builder model")
        dev_ref, qa_ref = self._native_execution_ref(candidate), self._native_execution_ref(att)
        if (candidate["pool_id"] == att["pool_id"] and att["pool_id"] in ("work_codex", "deepseek")
                and (not dev_ref or not qa_ref)):
            raise EngineError(409, "EXECUTOR_EVIDENCE_MISMATCH", "same-pool QA requires distinct native adapter session receipts")
        if ((dev_ref and dev_ref == qa_ref) or
                (candidate["session_id"] and candidate["session_id"] == att["session_id"])):
            raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "QA must use a native session distinct from the original builder")
        return {"executor_family": raw_family, "executor_identity_basis": basis}

    def _verify_codex_qa_report(
        self, conn, att, candidate, event_type, body, reported_sha, expected_sha, worktree_manager, brain_dir,
    ) -> dict[str, Any]:
        if att["pool_id"] != "work_codex" or att["client_entrypoint"] != "codex_cli_exec":
            raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "QA attempt was not admitted for managed Codex CLI")
        if candidate and candidate["model_id"] == att["model_id"]:
            raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "QA reviewer must differ from the original executor")
        if (not candidate or candidate["active_attempt_id"] != att["attempt_id"] or att["cancel_requested"]
                or (att["lease_expires_at"] or 0) <= self._now()):
            raise EngineError(409, "INVALID_STATE", "managed Codex QA requires the active review of a verified candidate")
        if not re.fullmatch(r"[0-9a-f]{40}", reported_sha) or not (
            candidate["verified_commit_sha"] == reported_sha == expected_sha == body.get("checked_sha")
        ):
            raise EngineError(409, "QA_SHA_MISMATCH", "managed Codex QA must review the current verified SHA")
        events = conn.execute(
            "SELECT event_type,source FROM events "
            "WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type IN ('qa.dispatched','attempt.stop_confirmed')",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchall()
        if not any(event["event_type"] == "qa.dispatched" for event in events):
            raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "managed Codex QA requires a QA dispatch")
        stopped = self._current_stop_proof(conn, att, adapter="codex_cli_adapter")
        if not self._matched_codex_params(conn, att) or not stopped:
            raise EngineError(409, "QA_EVIDENCE_PENDING", "managed Codex QA requires matched parameters and confirmed exit")
        executor_evidence = self._qa_executor_evidence(conn, att, candidate, att["observed_model"], brain_dir)
        findings = body.get("findings")
        if (body.get("verdict") != event_type[3:] or not isinstance(findings, list)
                or any(not isinstance(item, str) or not item.strip() for item in findings)
                or (event_type == "QA_FAILED" and (not findings or body.get("failure_kind") != "candidate"))):
            raise EngineError(409, "QA_INCONCLUSIVE", "managed Codex QA requires a structured verdict and candidate findings")
        if (att["workspace_path"] or candidate["repo_ref"]) and not self._review_checkout_matches(
            conn, att, reported_sha, worktree_manager,
        ):
            raise EngineError(409, "QA_CHECKOUT_MISMATCH", "managed Codex QA requires a clean checkout of the verified SHA")
        return {
            **executor_evidence,
            "managed_adapter": "codex_cli_adapter",
            "reviewed_attempt_id": candidate["attempt_id"],
            "target_commit_sha": expected_sha,
            "sha_matched": True,
            "observed_model": att["observed_model"],
            "observed_effort": att["observed_effort"],
        }

    def _verify_deepseek_qa_report(
        self, conn, att, candidate, event_type, body, reported_sha, expected_sha, worktree_manager, brain_dir,
    ) -> dict[str, Any]:
        if att["pool_id"] != "deepseek" or att["client_entrypoint"] not in (
            "deepseek_harness_headless",
            "deepseek_harness_desktop",
        ):
            raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "QA attempt was not admitted for managed DeepSeek")
        if candidate and candidate["model_id"] == att["model_id"]:
            raise EngineError(403, "SELF_REVIEW_FORBIDDEN", "QA reviewer must differ from the original executor")
        if (not candidate or candidate["active_attempt_id"] != att["attempt_id"] or att["cancel_requested"]
                or (att["lease_expires_at"] or 0) <= self._now()):
            raise EngineError(409, "INVALID_STATE", "managed DeepSeek QA requires the active review of a verified candidate")
        if not re.fullmatch(r"[0-9a-f]{40}", reported_sha) or not (
            candidate["verified_commit_sha"] == reported_sha == expected_sha == body.get("checked_sha")
        ):
            raise EngineError(409, "QA_SHA_MISMATCH", "managed DeepSeek QA must review the current verified SHA")
        events = conn.execute(
            "SELECT event_type,source FROM events "
            "WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type IN ('qa.dispatched','attempt.stop_confirmed')",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchall()
        if not any(event["event_type"] == "qa.dispatched" for event in events):
            raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "managed DeepSeek QA requires a QA dispatch")
        stopped = self._current_stop_proof(conn, att, adapter="deepseek_harness_adapter")
        if not self._matched_deepseek_params(conn, att) or not stopped:
            raise EngineError(409, "QA_EVIDENCE_PENDING", "managed DeepSeek QA requires matched parameters and confirmed exit")
        executor_evidence = self._qa_executor_evidence(conn, att, candidate, att["observed_model"], brain_dir)
        findings = body.get("findings")
        if (body.get("verdict") != event_type[3:] or not isinstance(findings, list)
                or any(not isinstance(item, str) or not item.strip() for item in findings)
                or (event_type == "QA_FAILED" and (not findings or body.get("failure_kind") != "candidate"))):
            raise EngineError(409, "QA_INCONCLUSIVE", "managed DeepSeek QA requires a structured verdict and candidate findings")
        if (att["workspace_path"] or candidate["repo_ref"]) and not self._review_checkout_matches(
            conn, att, reported_sha, worktree_manager,
        ):
            raise EngineError(409, "QA_CHECKOUT_MISMATCH", "managed DeepSeek QA requires a clean checkout of the verified SHA")
        return {
            **executor_evidence,
            "managed_adapter": "deepseek_adapter",
            "reviewed_attempt_id": candidate["attempt_id"],
            "target_commit_sha": expected_sha,
            "sha_matched": True,
            "observed_model": att["observed_model"],
            "observed_effort": att["observed_effort"],
        }

    def _readonly_report(self, conn, att, ev_type, body, commit_sha, evidence_ref, now):
        """Return True if this transition is complete, otherwise use ordinary progress/stop handling."""
        if commit_sha or ev_type not in ("ACCEPTED", "PROGRESS", "COMPLETED_READONLY", "FAILED", "CANCELLED"):
            raise EngineError(403, "READONLY_REQUIRED", "只读成员不能提交代码、QA 结论或更改任务状态")
        allowed = {"mcp_binding_id", "mcp_client_app", "mcp_session_id", "summary", "note", "reason", "checked_sha"}
        if set(body) - allowed or any(not isinstance(v, str) or len(v) > 4000 for v in body.values()):
            raise EngineError(422, "INVALID_REQUEST", "只读任务仅接收公开文字摘要、说明、原因和核对的基线")
        if ev_type == "CANCELLED":
            return False
        if att["cancel_requested"] or att["status"] == "RECONCILING" or (att["lease_expires_at"] or 0) <= now:
            raise EngineError(409, "INVALID_STATE", "已取消或已过期，须停止处理并确认取消")
        if ev_type == "FAILED":
            return False
        if ev_type == "ACCEPTED":
            if att["status"] != "DISPATCHING":
                raise EngineError(409, "ALREADY_CLAIMED", "该只读单已领取，请核对原领取回执")
            conn.execute(
                "UPDATE attempts SET status='RUNNING',task_progress_at=?,updated_at=? WHERE attempt_id=?",
                (now, _iso_from_ts(now), att["attempt_id"]),
            )
            return True
        if att["status"] != "RUNNING":
            raise EngineError(409, "NOT_CLAIMED", "须先使用 ACCEPTED 明确领取该只读单")
        if ev_type == "PROGRESS":
            return False
        _clean_text(body.get("summary"), "summary", max_len=4000)
        evidence = _clean_text(evidence_ref, "evidence_ref", max_len=500)
        task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (att["task_id"],)).fetchone()
        if task["active_attempt_id"] != att["attempt_id"] or task["lane"] != "L0_READONLY":
            raise EngineError(409, "INVALID_STATE", "只读任务已变更")
        if task["base_sha"] and task["base_sha"] != body.get("checked_sha"):
            raise EngineError(409, "BASE_MISMATCH", "检查的 SHA 与任务基线不一致")
        self._finish_readonly(conn, att, evidence, _iso_from_ts(now))
        return True

    def receive_client_report(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        report_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
        evidence_ref: str | None = None,
        session_id: str | None = None,
        source: str = "client",
        brain_dir: Path | str | None = None,
        writer_token: str | None = None,
        mcp_binding_id: str | None = None,
        worktree_manager=None,
    ) -> dict[str, Any]:
        clean_report_id = _clean_text(report_id, "report_id", max_len=128)
        ev_type = _clean_text(event_type, "event_type", max_len=64).upper()
        body = payload if isinstance(payload, dict) else {}

        if (ev_type not in FORBIDDEN_CLIENT_STATUSES and ev_type not in
                ("PROGRESS", "SUBMITTED", "FAILED", "CANCELLED", "QA_PASSED", "QA_FAILED",
                 "ACCEPTED", "COMPLETED_READONLY")):
            raise EngineError(422, "INVALID_REQUEST", f"unsupported client report event_type: {ev_type}")

        payload_hash = _canonical_hash(
            {"event_type": ev_type, "payload": body, "commit_sha": commit_sha or "", "evidence_ref": evidence_ref or ""}
        )

        reject_info: tuple[int, str, str] | None = None
        qa_model_verification: dict[str, Any] | None = None
        effective_brain_dir = Path(brain_dir) if brain_dir is not None else self.agy_brain_dir
        now = self._now()
        now_iso = _iso_from_ts(now)
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND task_id=? AND dispatch_id=?",
                (attempt_id, task_id, dispatch_id),
            ).fetchone()
            if mcp_binding_id is not None:
                if att is None or not session_id or att["session_id"] != session_id:
                    raise EngineError(403, "SESSION_MISMATCH", "不属于当前执行的 MCP 回报")
                session = conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
                self._check_mcp_session(conn, session, mcp_binding_id, att["model_id"], self._now())
            readonly_pull = att is not None and att["client_entrypoint"] == "mcp_readonly"
            if readonly_pull and not mcp_binding_id:
                raise EngineError(403, "SESSION_MISMATCH", "只读任务仅接受指定成员的 MCP 回报")
            if not readonly_pull and ev_type in ("ACCEPTED", "COMPLETED_READONLY"):
                raise EngineError(403, "READONLY_REQUIRED", "此回报仅用于 MCP 只读领取")
            if ev_type in ("CANCELLED", "FAILED") and body.get("reason") == "readonly_completed_slot_released":
                raise EngineError(422, "RESERVED_REASON", "只读完成标记由服务端保留")
            writer = None
            if writer_token is not None or source in ("bridge_client", "antigravity-8766") or self._writer_binding(conn, att):
                writer = self._authenticate_writer(conn, att, task_id, session_id, writer_token,
                                                   [report_id, event_type, body, commit_sha, evidence_ref])
                source = writer["client"]
                if any(k in body for k in ("actor", "member", "client", "source", "writer", "model_verification",
                                           "event_type", "session_id", "commit_sha", "session_token", "authorization")):
                    raise EngineError(422, "INVALID_REQUEST", "身份及审核字段由服务端生成")
            if ev_type in FORBIDDEN_CLIENT_STATUSES or str(body.get("status", "")).upper() in FORBIDDEN_CLIENT_STATUSES:
                reject_info = (403, "FORBIDDEN_ROLE_TRANSITION", "客户端不能宣布验证通过或合并")
            elif att is None:
                reject_info = (404, "NOT_FOUND", "attempt/task/dispatch triplet not found")
            elif att["session_id"] is not None and session_id is not None and att["session_id"] != session_id:
                reject_info = (403, "SESSION_MISMATCH", "report session_id does not match attempt session_id")
            elif att["status"] == "RECONCILING" and (writer or source == "bridge_client") and conn.execute(
                "SELECT 1 FROM events WHERE attempt_id=? AND dispatch_id=?"
                " AND event_type='attempt.dispatch_uncertain' LIMIT 1",
                (attempt_id, dispatch_id),
            ).fetchone():
                reject_info = (409, "DISPATCH_UNCERTAIN", "dispatch requires verified runner reconciliation")
            else:
                # Duplicate / conflict check on (task_id, attempt_id, dispatch_id, report_id)
                dup = conn.execute(
                    """
                    SELECT payload_hash FROM events
                    WHERE task_id=? AND attempt_id=? AND dispatch_id=? AND report_id=?
                    """,
                    (task_id, attempt_id, dispatch_id, clean_report_id),
                ).fetchone()
                if dup is not None:
                    if dup["payload_hash"] == payload_hash:
                        return {"outcome": "DUPLICATE", "attempt": self._attempt_dict(att)}
                    reject_info = (409, "IDEMPOTENCY_CONFLICT", "report_id reused with different payload")

                if reject_info is None:
                    if writer:
                        self._require_live_writer(conn, att, cancelling=ev_type == "CANCELLED")
                    if att["status"] in TERMINAL_ATTEMPT_STATUSES:
                        reject_info = (409, "INVALID_STATE", f"attempt already terminal: {att['status']}")
                    elif readonly_pull and self._readonly_report(
                            conn, att, ev_type, body, commit_sha, evidence_ref, self._now()):
                        pass  # Transition written. Audit below is shared with other reports.
                    elif ev_type == "SUBMITTED" and conn.execute(
                        "SELECT 1 FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                        "AND event_type='qa.dispatched'", (task_id, attempt_id, dispatch_id),
                    ).fetchone():
                        reject_info = (403, "FORBIDDEN_ROLE_TRANSITION", "read-only QA cannot submit a candidate")
                    elif ev_type == "SUBMITTED":
                        sha = _clean_text(commit_sha, "commit_sha", required=False, max_len=64)
                        if att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now():
                            reject_info = (409, "INVALID_STATE", "cancelled or expired execution cannot submit")
                        elif (source == "codex_cli_adapter" or att["client_entrypoint"] == "codex_cli_exec") and not self._matched_codex_params(conn, att):
                            reject_info = (409, "EXECUTOR_EVIDENCE_MISMATCH", "managed Codex submission requires matched execution parameters")
                        elif not sha:
                            reject_info = (422, "INVALID_REQUEST", "SUBMITTED report requires commit_sha")
                        elif self._invalidated_candidate(conn, task_id, sha) or (
                            (writer or source in ("codex_cli_adapter", "deepseek_adapter"))
                            and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)):
                            reject_info = (409, "INVALID_CANDIDATE", "须提交本次执行的新完整 SHA")
                        elif att["status"] not in ("DISPATCHING", "RUNNING", "RECONCILING"):
                            reject_info = (409, "INVALID_STATE", f"cannot submit from {att['status']}")
                        else:
                            conn.execute(
                                """
                                UPDATE attempts
                                SET status='SUBMITTED', commit_sha=?, evidence_ref=?, task_progress_at=?, updated_at=?
                                WHERE attempt_id=?
                                """,
                                (sha, evidence_ref, now, now_iso, attempt_id),
                            )
                    elif ev_type == "PROGRESS":
                        if att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now():
                            reject_info = (409, "INVALID_STATE", "cancelled or expired execution cannot report progress")
                        elif att["status"] not in ("DISPATCHING", "RUNNING", "RECONCILING"):
                            reject_info = (409, "INVALID_STATE", f"cannot report progress from {att['status']}")
                        else:
                            conn.execute(
                                "UPDATE attempts SET status='RUNNING', task_progress_at=?, updated_at=? WHERE attempt_id=?",
                                (now, now_iso, attempt_id),
                            )
                    elif ev_type == "FAILED":
                        reason = str(body.get("reason") or "client_failed")
                        conn.execute(
                            """
                            UPDATE attempts
                            SET status='FAILED', failure_reason=?, evidence_ref=COALESCE(?, evidence_ref), updated_at=?
                            WHERE attempt_id=?
                            """,
                            (reason, evidence_ref, now_iso, attempt_id),
                        )
                        conn.execute(
                            "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                            (now_iso, task_id, attempt_id),
                        )
                    elif ev_type in ("QA_PASSED", "QA_FAILED"):
                        expected_family = str(att["model_id"]).strip().lower()
                        requested_effort = str(att["effort"]).strip().lower()
                        review_dispatch = self._qa_dispatch_binding(conn, att)
                        review_task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                        if not review_dispatch:
                            reject_info = (403, "FORBIDDEN_ROLE_TRANSITION", "only a dedicated QA dispatch may issue a verdict")
                        elif (not review_task or review_task["active_attempt_id"] != attempt_id
                              or att["cancel_requested"] or (att["lease_expires_at"] or 0) <= self._now()):
                            reject_info = (409, "INVALID_STATE", "cancelled, expired or inactive QA cannot issue a verdict")
                        elif (review_dispatch.get("reviewed_attempt_id") != review_task["verified_attempt_id"]
                              or review_dispatch.get("target_commit_sha") != att["commit_sha"]
                              or (review_task["verified_attempt_id"] and
                                  (review_task["status"] != "VERIFIED" or review_task["verified_commit_sha"] != att["commit_sha"]))):
                            reject_info = (409, "QA_BINDING_STALE", "QA was not dispatched for the current candidate attempt and SHA")
                        elif expected_family not in self.profiles.qa_route_models:
                            reject_info = (
                                403,
                                "FORBIDDEN_ROLE_TRANSITION",
                                f"only dedicated QA reviewer may report {ev_type}, rejected {att['model_id']}",
                            )
                        elif att["status"] not in ("DISPATCHING", "RUNNING", "RECONCILING"):
                            reject_info = (409, "INVALID_STATE", f"cannot report {ev_type} from {att['status']}")
                        else:
                            reported_sha = _clean_text(commit_sha, "commit_sha", required=False, max_len=64)
                            expected_sha = str(att["commit_sha"] or "").strip()
                            body_checked_sha = str(body.get("checked_sha") or "").strip()
                            if not reported_sha:
                                reject_info = (422, "INVALID_REQUEST", f"{ev_type} report requires explicit commit_sha")
                            elif expected_sha and reported_sha != expected_sha:
                                reject_info = (
                                    409,
                                    "QA_SHA_MISMATCH",
                                    f"QA reported commit_sha {reported_sha} != target_commit_sha {expected_sha}",
                                )
                            elif body_checked_sha and expected_sha and body_checked_sha != expected_sha:
                                reject_info = (
                                    409,
                                    "QA_SHA_MISMATCH",
                                    f"QA payload checked_sha {body_checked_sha} != target_commit_sha {expected_sha}",
                                )
                            else:
                                # Unified server-side QA verification (applies identically to 8766 & 8770):
                                # require bound session + explicit dispatch_id marker in transcript + matching Hydrogen family!
                                bound_sid = att["session_id"] or session_id
                                srow = (
                                    conn.execute("SELECT * FROM sessions WHERE session_id=?", (bound_sid,)).fetchone()
                                    if bound_sid
                                    else None
                                )
                                candidate = conn.execute(
                                    "SELECT t.active_attempt_id,t.verified_commit_sha,t.repo_ref,a.*,"
                                    "s.external_session_ref FROM tasks t JOIN attempts a ON a.attempt_id=t.verified_attempt_id "
                                    "LEFT JOIN sessions s ON s.session_id=a.session_id WHERE t.task_id=?", (task_id,),
                                ).fetchone()
                                if source == "codex_cli_adapter":
                                    try:
                                        qa_model_verification = self._verify_codex_qa_report(
                                            conn, att, candidate, ev_type, body, reported_sha,
                                            expected_sha, worktree_manager, effective_brain_dir,
                                        )
                                    except EngineError as exc:
                                        reject_info = (exc.status, exc.code, exc.detail)
                                    else:
                                        passed = ev_type == "QA_PASSED"
                                        reason = str(body.get("summary") or "qa_review_failed")
                                        conn.execute(
                                            "UPDATE attempts SET status=?, failure_reason=?, "
                                            "evidence_ref=COALESCE(?, evidence_ref), task_progress_at=?, updated_at=? "
                                            "WHERE attempt_id=?",
                                            ("VERIFIED" if passed else "FAILED", None if passed else reason[:500],
                                             evidence_ref, now, now_iso, attempt_id),
                                        )
                                        conn.execute(
                                            "UPDATE tasks SET active_attempt_id=NULL, updated_at=? "
                                            "WHERE task_id=? AND active_attempt_id=?",
                                            (now_iso, task_id, attempt_id),
                                        )
                                elif source == "deepseek_adapter":
                                    try:
                                        qa_model_verification = self._verify_deepseek_qa_report(
                                            conn, att, candidate, ev_type, body, reported_sha,
                                            expected_sha, worktree_manager, effective_brain_dir,
                                        )
                                    except EngineError as exc:
                                        reject_info = (exc.status, exc.code, exc.detail)
                                    else:
                                        passed = ev_type == "QA_PASSED"
                                        reason = str(body.get("summary") or "qa_review_failed")
                                        conn.execute(
                                            "UPDATE attempts SET status=?, failure_reason=?, "
                                            "evidence_ref=COALESCE(?, evidence_ref), task_progress_at=?, updated_at=? "
                                            "WHERE attempt_id=?",
                                            ("VERIFIED" if passed else "FAILED", None if passed else reason[:500],
                                             evidence_ref, now, now_iso, attempt_id),
                                        )
                                        conn.execute(
                                            "UPDATE tasks SET active_attempt_id=NULL, updated_at=? "
                                            "WHERE task_id=? AND active_attempt_id=?",
                                            (now_iso, task_id, attempt_id),
                                        )
                                elif candidate and (
                                    not writer or not self._writer_binding(conn, self.get_attempt(candidate["attempt_id"]))
                                    or not srow or source != "antigravity-8766" or srow["adapter_id"] != source
                                    or not session_id or session_id != att["session_id"]
                                    or srow["status"] != "ACTIVE" or srow["trust_level"] not in ("L2", "L3")
                                    or not srow["session_token_hash"] or (srow["token_expires_at"] or 0) <= now
                                    or srow["requested_model"] != expected_family or not candidate["external_session_ref"]
                                    or not srow["external_session_ref"]
                                    or srow["external_session_ref"] == candidate["external_session_ref"]
                                    or candidate["model_id"] == expected_family or candidate["active_attempt_id"] != attempt_id
                                    or candidate["verified_commit_sha"] != reported_sha or reported_sha != expected_sha
                                    or not conn.execute(
                                        "SELECT 1 FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                                        "AND event_type='qa.dispatched'", (task_id, attempt_id, dispatch_id),
                                    ).fetchone()
                                ):
                                    reject_info = (403, "SESSION_MISMATCH", "current candidate requires distinct bound QA")
                                elif candidate and (
                                    body_checked_sha != reported_sha or body.get("verdict") != ev_type[3:]
                                    or (ev_type == "QA_FAILED" and (body.get("failure_kind") != "candidate"
                                        or not isinstance(body.get("findings"), list)
                                        or not any(isinstance(x, str) and x.strip() for x in body["findings"])))
                                ):
                                    reject_info = (409, "QA_INCONCLUSIVE", "需要明确的同 SHA 裁决；基础设施故障请回报 FAILED")
                                elif candidate and not self._review_checkout_matches(conn, att, reported_sha, worktree_manager):
                                    reject_info = (409, "QA_CHECKOUT_MISMATCH", "独立复核工作区必须干净且位于当前候选版本")
                                elif srow is None or not str(srow["external_session_ref"] or "").strip():
                                    reject_info = (
                                        403,
                                        "SESSION_MISMATCH",
                                        "independent QA report requires an active L2+ bound session",
                                    )
                                else:
                                    obs = inspect_dispatch_execution_model(
                                        brain_dir=effective_brain_dir,
                                        conversation_id=str(srow["external_session_ref"]),
                                        dispatch_id=dispatch_id,
                                    )
                                    if not obs.get("evidence_found"):
                                        # Log arrived late or current dispatch_id marker missing (NO time-window fallback!).
                                        # Keep attempt pending verification and DO NOT consume report_id so client can retry.
                                        conn.execute(
                                            "UPDATE attempts SET status='RUNNING', task_progress_at=?, updated_at=? WHERE attempt_id=?",
                                            (now, now_iso, attempt_id),
                                        )
                                        self._append_event(
                                            conn,
                                            event_type="qa.evidence_pending",
                                            source=source,
                                            task_id=task_id,
                                            attempt_id=attempt_id,
                                            session_id=bound_sid,
                                            dispatch_id=dispatch_id,
                                            report_id=None,
                                            payload_summary={
                                                "code": "QA_EVIDENCE_PENDING",
                                                "event_type": ev_type,
                                                "report_id_unconsumed": clean_report_id,
                                                "commit_sha": reported_sha,
                                                "marker_found": bool(obs.get("marker_found")),
                                            },
                                        )
                                        pending_att = conn.execute(
                                            "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
                                        ).fetchone()
                                        return {
                                            "outcome": "PENDING_VERIFICATION",
                                            "code": "QA_EVIDENCE_PENDING",
                                            "retryable": True,
                                            "detail": (
                                                f"dispatch {dispatch_id} 的本地执行记录尚未就绪或缺少本次派单标记，"
                                                f"已保持待核对（未消耗原 report_id，可原样重试）"
                                            ),
                                            "attempt": self._attempt_dict(pending_att),
                                        }

                                    observed_models = list(obs.get("observed_models") or [])
                                    observed_families = list(obs.get("observed_families") or [])
                                    observed_efforts = list(obs.get("observed_efforts") or [])
                                    family_matched = bool(observed_models) and all(
                                        parse_observed_antigravity_model(m)[0] == expected_family
                                        for m in observed_models
                                    )
                                    if not family_matched:
                                        reject_info = (
                                            409,
                                            "QA_MODEL_FAMILY_MISMATCH",
                                            (
                                                f"dispatch {dispatch_id} observed model family {observed_families} "
                                                f"({observed_models}) does not match expected QA reviewer {expected_family}; "
                                                f"cannot count as independent QA"
                                            ),
                                        )
                                    else:
                                        executor_evidence = {}
                                        if candidate:
                                            try:
                                                executor_evidence = self._qa_executor_evidence(
                                                    conn, att, candidate, expected_family, effective_brain_dir)
                                            except EngineError as exc:
                                                reject_info = (exc.status, exc.code, exc.detail)
                                        if reject_info is None:
                                            effort_deviation = bool(observed_efforts) and any(
                                                e != requested_effort for e in observed_efforts
                                            )
                                            qa_model_verification = {
                                                **executor_evidence,
                                                "evidence_found": True,
                                                "scope_matched_by": obs.get("scope_matched_by"),
                                                "step_count": obs.get("step_count", 0),
                                                "expected_family": expected_family,
                                                "requested_effort": requested_effort,
                                                "session_trust_level": srow["trust_level"],
                                                "target_commit_sha": expected_sha or reported_sha,
                                                "sha_matched": True,
                                                "observed_models": observed_models,
                                                "observed_families": observed_families,
                                                "observed_efforts": observed_efforts,
                                                "observed_model": obs.get("primary_model"),
                                                "observed_family": obs.get("primary_family"),
                                                "observed_effort": obs.get("primary_effort"),
                                                "family_matched": True,
                                                "effort_deviation": effort_deviation,
                                            }
                                            if candidate:
                                                qa_model_verification["reviewed_attempt_id"] = candidate["attempt_id"]
                                            param_st = "DEVIATED" if effort_deviation else "MATCHED"
                                            obs_m_val = str(obs.get("primary_model") or "UNKNOWN")
                                            obs_e_val = str(obs.get("primary_effort") or "UNKNOWN")
                                            if ev_type == "QA_PASSED":
                                                conn.execute(
                                                    """
                                                    UPDATE attempts
                                                    SET status='VERIFIED', commit_sha=?, evidence_ref=COALESCE(?, evidence_ref),
                                                        observed_model=?, observed_effort=?, param_verification_status=?,
                                                        task_progress_at=?, updated_at=?
                                                    WHERE attempt_id=?
                                                    """,
                                                    (reported_sha, evidence_ref, obs_m_val, obs_e_val, param_st, now, now_iso, attempt_id),
                                                )
                                                conn.execute(
                                                    "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                                                    (now_iso, task_id, attempt_id),
                                                )
                                            else:
                                                reason = str(body.get("summary") or body.get("reason") or "qa_review_failed")
                                                conn.execute(
                                                    """
                                                    UPDATE attempts
                                                    SET status='FAILED', commit_sha=?, failure_reason=?,
                                                        evidence_ref=COALESCE(?, evidence_ref),
                                                        observed_model=?, observed_effort=?, param_verification_status=?,
                                                        task_progress_at=?, updated_at=?
                                                    WHERE attempt_id=?
                                                    """,
                                                    (reported_sha, reason[:500], evidence_ref, obs_m_val, obs_e_val, param_st, now, now_iso, attempt_id),
                                                )
                                                conn.execute(
                                                    "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                                                    (now_iso, task_id, attempt_id),
                                                )
                    elif ev_type == "CANCELLED":
                        reason = str(body.get("reason") or "confirmed_cancelled")
                        conn.execute(
                            """
                            UPDATE attempts
                            SET status='CANCELLED', failure_reason=?, updated_at=?
                            WHERE attempt_id=?
                            """,
                            (reason, now_iso, attempt_id),
                        )
                        conn.execute(
                            "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                            (now_iso, task_id, attempt_id),
                        )

                if reject_info is None:
                    logged_event_type = (
                        f"qa.{ev_type[3:].lower()}" if ev_type in ("QA_PASSED", "QA_FAILED") else f"client.{ev_type.lower()}"
                    )
                    summary_payload = {**body, "event_type": ev_type, "commit_sha": commit_sha or att["commit_sha"]}
                    if writer:
                        summary_payload["writer"] = writer
                    if qa_model_verification is not None:
                        summary_payload["model_verification"] = qa_model_verification
                    self._append_event(
                        conn,
                        event_type=logged_event_type,
                        source=source,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        session_id=session_id or att["session_id"],
                        dispatch_id=dispatch_id,
                        report_id=clean_report_id,
                        payload_hash=payload_hash,
                        payload_summary=summary_payload,
                        evidence_ref=evidence_ref,
                    )
                    updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                    out_res: dict[str, Any] = {"outcome": "RECORDED", "attempt": self._attempt_dict(updated)}
                    if ev_type == "SUBMITTED":
                        self._enqueue_outbox(
                            conn,
                            task_id=task_id,
                            attempt_id=attempt_id,
                            event_type="ATTEMPT_SUBMITTED",
                            idempotency_key=f"submitted:{attempt_id}",
                            payload={"commit_sha": commit_sha or att["commit_sha"]},
                        )
                    if qa_model_verification is not None:
                        out_res["model_verification"] = qa_model_verification
                        if ev_type == "QA_PASSED":
                            self._enqueue_outbox(
                                conn,
                                task_id=task_id,
                                attempt_id=attempt_id,
                                event_type="QA_PASSED",
                                idempotency_key=f"qa_passed:{attempt_id}",
                                payload={
                                    "commit_sha": commit_sha or att["commit_sha"],
                                    "reviewer_model": att["model_id"],
                                    "reviewed_attempt_id": qa_model_verification.get("reviewed_attempt_id"),
                                },
                            )
                        elif ev_type == "QA_FAILED" and qa_model_verification.get("reviewed_attempt_id"):
                            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                            out_res["returned"] = self._return_candidate(
                                conn, task, "independent_qa", "QA_FAILED", candidate["model_id"], attempt_id,
                            )
                            self._enqueue_outbox(
                                conn,
                                task_id=task_id,
                                attempt_id=attempt_id,
                                event_type="QA_FAILED",
                                idempotency_key=f"qa_failed:{attempt_id}",
                                payload={
                                    "commit_sha": commit_sha or att["commit_sha"],
                                    "reviewer_model": att["model_id"],
                                    "reviewed_attempt_id": qa_model_verification.get("reviewed_attempt_id"),
                                    "reason": str(body.get("summary") or body.get("reason") or "qa_review_failed")[:500],
                                    "findings": body.get("findings") or [],
                                },
                            )
                    return out_res

        st, cd, dt = reject_info
        self._audit_rejection(code=cd, detail=dt, source=source, task_id=task_id, attempt_id=attempt_id, session_id=session_id, dispatch_id=dispatch_id)
        raise EngineError(st, cd, dt)

    # ---------------------------------------------- Timeout, Cancel & Reconciliation

    def hold_uncertain_dispatch(self, *, attempt_id: str, dispatch_id: str, source: str) -> dict[str, Any]:
        """Keep the original attempt and worktree occupied until the runner can be reconciled."""
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt not found")
            if att["status"] in ("QUEUED", "DISPATCHING", "RUNNING", "RECONCILING"):
                held = conn.execute(
                    "SELECT 1 FROM events WHERE attempt_id=? AND dispatch_id=?"
                    " AND event_type='attempt.dispatch_uncertain' LIMIT 1",
                    (attempt_id, dispatch_id),
                ).fetchone()
                if att["status"] == "RECONCILING" and held:
                    return self._attempt_dict(att)
                conn.execute(
                    "UPDATE attempts SET status='RECONCILING', updated_at=? WHERE attempt_id=?",
                    (self._now_iso(), attempt_id),
                )
                self._append_event(
                    conn,
                    event_type="attempt.dispatch_uncertain",
                    source=source,
                    payload_summary={"previous_status": att["status"]},
                    task_id=att["task_id"],
                    attempt_id=attempt_id,
                    dispatch_id=dispatch_id,
                    session_id=att["session_id"],
                )
                att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            return self._attempt_dict(att)

    def reconcile_timeouts(self) -> list[dict[str, Any]]:
        """Move timed-out DISPATCHING/RUNNING attempts into RECONCILING while retaining slot & dispatch_id."""
        now = self._now()
        now_iso = _iso_from_ts(now)
        moved: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM attempts
                WHERE status IN ('DISPATCHING', 'RUNNING')
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (now,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE attempts SET status='RECONCILING', updated_at=? WHERE attempt_id=?",
                    (now_iso, row["attempt_id"]),
                )
                self._append_event(
                    conn,
                    event_type="attempt.reconciling",
                    source="engine",
                    task_id=row["task_id"],
                    attempt_id=row["attempt_id"],
                    session_id=row["session_id"],
                    dispatch_id=row["dispatch_id"],
                    payload_summary={"previous_status": row["status"], "reason": "lease_timeout"},
                )
                updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (row["attempt_id"],)).fetchone()
                moved.append(self._attempt_dict(updated))
        return moved

    @staticmethod
    def _current_stop_proof(conn, att, *, event_id="", adapter=""):
        """Return only the most recent, non-retracted stop observation for this execution.

        Credential lifetime controls when an attestation can be made. Revocation also
        invalidates its use later. Never fall back to an older proof on rejection.
        """
        ev = conn.execute(
            "SELECT * FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
            "AND event_type IN ('attempt.stop_confirmed','attempt.stop_unconfirmed',"
            "'attempt.reconciled_running','client.progress','client.accepted',"
            "'attempt.session_attached','bridge.writer_bound','attempt.desktop_session_bound',"
            "'attempt.desktop_prompt_accepted') ORDER BY seq DESC LIMIT 1",
            (att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()
        if (not ev or ev["event_type"] != "attempt.stop_confirmed"
                or (event_id and event_id != ev["event_id"])
                or (adapter and adapter != ev["source"])
                or ev["source"] not in TRUSTED_STOP_SOURCES
                or (ev["session_id"] or "") != (att["session_id"] or "")
                or not str(ev["evidence_ref"] or "").strip()):
            return None
        body = json.loads(ev["payload_summary"] or "{}")
        if body.get("client_state") != "STOPPED" or not body.get("credential_id"):
            return None
        cred = conn.execute(
            "SELECT 1 FROM runner_stop_credentials WHERE credential_id=? AND revoked_at IS NULL "
            "AND adapter_id=? AND task_id=? AND attempt_id=? AND dispatch_id=?",
            (body["credential_id"], ev["source"], att["task_id"], att["attempt_id"], att["dispatch_id"]),
        ).fetchone()
        return ev if cred else None

    def _finish_cancel_tx(self, conn, att, reason, source, basis, stop_event=None):
        stamp = self._now_iso()
        conn.execute("UPDATE attempts SET status='CANCELLED',cancel_requested=1,failure_reason=?,updated_at=? "
                     "WHERE attempt_id=?", (reason, stamp, att["attempt_id"]))
        conn.execute("UPDATE tasks SET active_attempt_id=NULL,updated_at=? WHERE task_id=? AND active_attempt_id=?",
                     (stamp, att["task_id"], att["attempt_id"]))
        audit = {"reason": reason, "previous_status": att["status"], "slot_released": True}
        if basis != "submitted":
            audit["basis"] = basis
        if stop_event:
            audit["stop_evidence_event_id"] = stop_event["event_id"]
        self._append_event(conn, event_type="attempt.cancelled", source=source, task_id=att["task_id"],
                           attempt_id=att["attempt_id"], dispatch_id=att["dispatch_id"], session_id=att["session_id"],
                           payload_summary=audit)

    def request_cancel(
        self, *, actor: str, task_id: str, attempt_id: str, dispatch_id: str, reason: str,
        release_after_stop: bool = False,
    ) -> dict[str, Any]:
        """Fence further work immediately. A release request is not itself a stop receipt."""
        if actor not in ("owner", "leader", "engine") or (release_after_stop and actor != "owner"):
            self._audit_rejection(code="AUTH_FAILED", detail="unauthorized cancel request", source=actor, task_id=task_id, attempt_id=attempt_id)
            raise EngineError(403, "AUTH_FAILED", "无权请求取消")
        clean_reason = _clean_text(reason, "reason", max_len=500)
        with self._attempt_lock(attempt_id), self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND task_id=? AND dispatch_id=?",
                (attempt_id, task_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt not found")
            if att["status"] in TERMINAL_ATTEMPT_STATUSES:
                return {"outcome": att["status"], "attempt": self._attempt_dict(att)}
            audit = {"reason": clean_reason}
            if att["status"] == "SUBMITTED":
                audit.update(previous_status="SUBMITTED", slot_released=True)
            elif release_after_stop:
                audit["release_after_stop"] = True
            self._append_event(conn, event_type="attempt.cancel_requested", source=actor, task_id=task_id,
                               attempt_id=attempt_id, session_id=att["session_id"], dispatch_id=dispatch_id,
                               payload_summary=audit)
            # Unlike an externally launched process, MCP pull cannot start without a server-acknowledged claim.
            unclaimed = att["client_entrypoint"] == "mcp_readonly" and not conn.execute(
                "SELECT 1 FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                "AND event_type='client.accepted' LIMIT 1", (task_id, attempt_id, dispatch_id)).fetchone()
            proof = self._current_stop_proof(conn, att) if release_after_stop else None
            if att["status"] == "SUBMITTED" or (release_after_stop and unclaimed) or proof:
                basis = "submitted" if att["status"] == "SUBMITTED" else (
                    "unclaimed_offer" if unclaimed else "trusted_adapter_stop_event")
                self._finish_cancel_tx(conn, att, clean_reason, actor, basis, proof)
            else:
                conn.execute("UPDATE attempts SET cancel_requested=1,updated_at=? WHERE attempt_id=?",
                             (self._now_iso(), attempt_id))
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            return {"outcome": "CANCELLED" if updated["status"] == "CANCELLED" else "CANCEL_REQUESTED",
                    "attempt": self._attempt_dict(updated)}

    def resolve_reconciliation(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        observed_status: str,
        commit_sha: str | None = None,
        evidence_ref: str | None = None,
        reason: str = "",
        extend_lease_seconds: float = 300.0,
        source: str = "adapter_status",
    ) -> dict[str, Any]:
        obs = observed_status.strip().upper()
        if obs not in ("RUNNING", "SUBMITTED", "FAILED", "CANCELLED", "UNKNOWN"):
            raise EngineError(422, "INVALID_REQUEST", f"invalid observed_status: {observed_status}")
        now = self._now()
        now_iso = _iso_from_ts(now)
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, dispatch_id),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt not found")
            if att["status"] != "RECONCILING":
                raise EngineError(409, "INVALID_STATE", f"attempt is {att['status']}, not RECONCILING")
            if obs == "SUBMITTED" and (att["client_entrypoint"] == "mcp_readonly" or self._qa_dispatch_binding(conn, att)):
                raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "read-only attempts cannot submit a candidate")
            if obs == "SUBMITTED" and (att["cancel_requested"] or (att["lease_expires_at"] or 0) <= now):
                raise EngineError(409, "INVALID_STATE", "cancelled or expired execution cannot submit")
            if (source == "owner" and obs in ("FAILED", "CANCELLED") and att["cancel_requested"]
                    and not self._current_stop_proof(conn, att)):
                raise EngineError(409, "SOURCE_STOP_UNCONFIRMED", "取消中的执行须先取得原成员或适配器的停止确认")
            if obs == "UNKNOWN":
                # Keep RECONCILING and hold slot; never auto-redispatch.
                self._append_event(
                    conn,
                    event_type="attempt.reconcile_unknown",
                    source=source,
                    task_id=att["task_id"],
                    attempt_id=attempt_id,
                    session_id=att["session_id"],
                    dispatch_id=dispatch_id,
                    payload_summary={"observed_status": "UNKNOWN", "reason": reason},
                )
            elif obs == "RUNNING":
                conn.execute(
                    "UPDATE attempts SET status='RUNNING', lease_expires_at=?, infra_heartbeat_at=?, updated_at=? WHERE attempt_id=?",
                    (now + float(extend_lease_seconds), now, now_iso, attempt_id),
                )
                self._append_event(
                    conn,
                    event_type="attempt.reconciled_running",
                    source=source,
                    task_id=att["task_id"],
                    attempt_id=attempt_id,
                    session_id=att["session_id"],
                    dispatch_id=dispatch_id,
                    payload_summary={"observed_status": "RUNNING"},
                )
            elif obs == "SUBMITTED":
                sha = _clean_text(commit_sha, "commit_sha", max_len=64)
                if self._invalidated_candidate(conn, att["task_id"], sha):
                    raise EngineError(409, "INVALID_CANDIDATE", "returned candidate SHA is invalid")
                conn.execute(
                    "UPDATE attempts SET status='SUBMITTED', commit_sha=?, evidence_ref=?, updated_at=? WHERE attempt_id=?",
                    (sha, evidence_ref, now_iso, attempt_id),
                )
                self._append_event(
                    conn,
                    event_type="attempt.reconciled_submitted",
                    source=source,
                    task_id=att["task_id"],
                    attempt_id=attempt_id,
                    session_id=att["session_id"],
                    dispatch_id=dispatch_id,
                    payload_summary={"commit_sha": sha},
                    evidence_ref=evidence_ref,
                )
            else:
                # Confirmed FAILED or CANCELLED releases slot while keeping task OPEN.
                conn.execute(
                    "UPDATE attempts SET status=?, failure_reason=?, updated_at=? WHERE attempt_id=?",
                    (obs, reason or f"reconciled_{obs.lower()}", now_iso, attempt_id),
                )
                conn.execute(
                    "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                    (now_iso, att["task_id"], attempt_id),
                )
                self._append_event(
                    conn,
                    event_type=f"attempt.reconciled_{obs.lower()}",
                    source=source,
                    task_id=att["task_id"],
                    attempt_id=attempt_id,
                    session_id=att["session_id"],
                    dispatch_id=dispatch_id,
                    payload_summary={"observed_status": obs, "reason": reason},
                )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt_dict(updated)

    # ---------------------------------------------- Deterministic Verifier & Owner

    def record_verification(
        self,
        *,
        actor: str,
        task_id: str,
        attempt_id: str,
        commit_sha: str,
        verify_cmd_id: str,
        exit_code: int,
        evidence_ref: str,
        log_summary: str = "",
    ) -> dict[str, Any]:
        """Record the verifier's result. The execution lease no longer applies after submission."""
        if actor != "verifier":
            self._audit_rejection(
                code="FORBIDDEN_ROLE_TRANSITION",
                detail="only local deterministic verifier can record verification results",
                source=actor,
                task_id=task_id,
                attempt_id=attempt_id,
            )
            raise EngineError(403, "FORBIDDEN_ROLE_TRANSITION", "仅本地确定性 Verifier 可提交验证结果")
        sha = _clean_text(commit_sha, "commit_sha", max_len=64)
        cmd_id = _clean_text(verify_cmd_id, "verify_cmd_id", max_len=128)
        ev_ref = _clean_text(evidence_ref, "evidence_ref", max_len=500)
        now_iso = self._now_iso()
        reject_info: tuple[int, str, str] | None = None
        with self._tx() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=? AND task_id=?", (attempt_id, task_id)).fetchone()
            if task is None or att is None:
                reject_info = (404, "NOT_FOUND", "task or attempt not found")
            elif att["client_entrypoint"] == "mcp_readonly" or self._qa_dispatch_binding(conn, att):
                reject_info = (403, "FORBIDDEN_ROLE_TRANSITION", "read-only attempts cannot be verified as candidates")
            elif task["active_attempt_id"] != attempt_id:
                reject_info = (409, "INVALID_STATE", "only the active candidate attempt can be verified")
            elif self._invalidated_candidate(conn, task_id, sha):
                reject_info = (409, "INVALID_CANDIDATE", "returned candidate SHA is invalid")
            elif att["status"] != "SUBMITTED":
                reject_info = (409, "INVALID_STATE", f"attempt must be SUBMITTED before verification, got {att['status']}")
            elif att["cancel_requested"]:
                reject_info = (409, "INVALID_STATE", "cancelled execution cannot be verified")
            elif att["commit_sha"] != sha:
                reject_info = (409, "SHA_MISMATCH", f"verifier SHA {sha} != submitted SHA {att['commit_sha']}")
            elif task["verify_cmd_id"] and task["verify_cmd_id"] != cmd_id:
                reject_info = (409, "VERIFY_CMD_MISMATCH", f"verify_cmd_id {cmd_id} != expected {task['verify_cmd_id']}")
            else:
                if int(exit_code) == 0:
                    conn.execute(
                        "UPDATE attempts SET status='VERIFIED', evidence_ref=?, updated_at=? WHERE attempt_id=?",
                        (ev_ref, now_iso, attempt_id),
                    )
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status='VERIFIED', active_attempt_id=NULL,
                            verified_attempt_id=?, verified_commit_sha=?, verified_evidence_ref=?,
                            updated_at=?
                        WHERE task_id=?
                        """,
                        (attempt_id, sha, ev_ref, now_iso, task_id),
                    )
                    self._append_event(
                        conn,
                        event_type="verification.passed",
                        source="verifier",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        session_id=att["session_id"],
                        dispatch_id=att["dispatch_id"],
                        payload_summary={"commit_sha": sha, "verify_cmd_id": cmd_id, "exit_code": 0, "log_summary": log_summary},
                        evidence_ref=ev_ref,
                    )
                    self._enqueue_outbox(
                        conn,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        event_type="VERIFY_PASSED",
                        idempotency_key=f"verify_passed:{attempt_id}",
                        payload={
                            "commit_sha": sha,
                            "verify_cmd_id": cmd_id,
                            "executor_model": att["model_id"],
                            "evidence_ref": ev_ref,
                        },
                    )
                else:
                    conn.execute(
                        """
                        UPDATE attempts
                        SET status='FAILED', evidence_ref=?, failure_reason=?, updated_at=?
                        WHERE attempt_id=?
                        """,
                        (ev_ref, f"verifier_exit_{int(exit_code)}", now_iso, attempt_id),
                    )
                    conn.execute(
                        "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                        (now_iso, task_id, attempt_id),
                    )
                    self._append_event(
                        conn,
                        event_type="verification.failed",
                        source="verifier",
                        task_id=task_id,
                        attempt_id=attempt_id,
                        session_id=att["session_id"],
                        dispatch_id=att["dispatch_id"],
                        payload_summary={"commit_sha": sha, "verify_cmd_id": cmd_id, "exit_code": int(exit_code), "log_summary": log_summary},
                        evidence_ref=ev_ref,
                    )
                    self._enqueue_outbox(
                        conn,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        event_type="VERIFY_FAILED",
                        idempotency_key=f"verify_failed:{attempt_id}",
                        payload={
                            "commit_sha": sha,
                            "verify_cmd_id": cmd_id,
                            "exit_code": int(exit_code),
                            "executor_model": att["model_id"],
                            "evidence_ref": ev_ref,
                            "reason": f"verifier_exit_{int(exit_code)}",
                            "log_summary": log_summary[:1000],
                        },
                    )
                t_out = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                a_out = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                return {"task": self._task_dict(t_out), "attempt": self._attempt_dict(a_out)}

        st, cd, dt = reject_info
        self._audit_rejection(code=cd, detail=dt, source=actor, task_id=task_id, attempt_id=attempt_id)
        raise EngineError(st, cd, dt)

    def approve_merge(
        self,
        *,
        actor: str,
        task_id: str,
        attempt_id: str,
        commit_sha: str,
        evidence_ref: str,
        merged_sha: str,
        reason: str = "Owner approved merge",
    ) -> dict[str, Any]:
        if actor != "owner":
            self._audit_rejection(code="AUTH_FAILED", detail="only owner can approve merge", source=actor, task_id=task_id, attempt_id=attempt_id)
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可审批合并")
        clean_merged_sha = _clean_text(merged_sha, "merged_sha", max_len=64)
        clean_reason = _clean_text(reason, "reason", max_len=500)
        now_iso = self._now_iso()
        reject_info: tuple[int, str, str] | None = None
        with self._tx() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                reject_info = (404, "NOT_FOUND", "task not found")
            elif task["status"] != "VERIFIED":
                reject_info = (409, "TASK_NOT_VERIFIED", f"merge requires VERIFIED task, got {task['status']}")
            elif (
                task["verified_attempt_id"] != attempt_id
                or task["verified_commit_sha"] != commit_sha
                or task["verified_evidence_ref"] != evidence_ref
            ):
                reject_info = (409, "STALE_APPROVAL", "approval binding does not match latest verified attempt/SHA/evidence")
            elif task["active_attempt_id"]:
                reject_info = (409, "ATTEMPT_IN_FLIGHT", "review has not completed")
            elif (review := self.review_constraints(task))["rejected"]:
                reject_info = (409, "QA_REJECTED", "independent reviewer rejected this SHA")
            elif not review["passed"]:
                reject_info = (409, "QA_REQUIRED", "independent review of the current candidate is incomplete")
            else:
                approval_id = uuid4().hex
                conn.execute(
                    """
                    INSERT INTO approvals(
                        approval_id, task_id, attempt_id, commit_sha, evidence_ref,
                        action, actor, reason, merged_sha, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'MERGE', ?, ?, ?, ?)
                    """,
                    (approval_id, task_id, attempt_id, commit_sha, evidence_ref, actor, clean_reason, clean_merged_sha, now_iso),
                )
                conn.execute(
                    "UPDATE tasks SET status='MERGED', merged_sha=?, updated_at=? WHERE task_id=?",
                    (clean_merged_sha, now_iso, task_id),
                )
                self._append_event(
                    conn,
                    event_type="task.merged",
                    source=actor,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    payload_summary={
                        "approval_id": approval_id,
                        "commit_sha": commit_sha,
                        "merged_sha": clean_merged_sha,
                        "reason": clean_reason,
                    },
                    evidence_ref=evidence_ref,
                )
                updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                return self._task_dict(updated)

        st, cd, dt = reject_info
        self._audit_rejection(code=cd, detail=dt, source=actor, task_id=task_id, attempt_id=attempt_id)
        raise EngineError(st, cd, dt)

    def close_task(self, *, actor: str, task_id: str, close_reason: str) -> dict[str, Any]:
        if actor != "owner":
            self._audit_rejection(code="AUTH_FAILED", detail="only owner can close tasks", source=actor, task_id=task_id)
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可关闭任务")
        reason = _clean_text(close_reason, "close_reason", max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise EngineError(404, "NOT_FOUND", "task not found")
            if task["status"] not in ("OPEN", "VERIFIED"):
                raise EngineError(409, "INVALID_STATE", f"cannot close task in status {task['status']}")
            if task["active_attempt_id"] is not None:
                raise EngineError(409, "ATTEMPT_IN_FLIGHT", "cannot close task while an attempt is still in-flight")
            conn.execute(
                "UPDATE tasks SET status='CLOSED', close_reason=?, updated_at=? WHERE task_id=?",
                (reason, now_iso, task_id),
            )
            self._append_event(
                conn,
                event_type="task.closed",
                source=actor,
                task_id=task_id,
                payload_summary={"close_reason": reason},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._task_dict(updated)

    def unfreeze_task(self, *, actor: str, task_id: str, reason: str) -> dict[str, Any]:
        """Explicitly allow Owner to re-authorize a frozen legacy OPEN task for a new Attempt."""
        if actor != "owner":
            self._audit_rejection(code="AUTH_FAILED", detail="only owner can unfreeze tasks", source=actor, task_id=task_id)
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可解冻历史任务派单资格")
        clean_reason = _clean_text(reason, "reason", max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise EngineError(404, "NOT_FOUND", "task not found")
            if task["status"] != "OPEN":
                raise EngineError(409, "INVALID_STATE", "only OPEN tasks can be unfrozen")
            conn.execute(
                "UPDATE tasks SET dispatch_frozen=0, freeze_reason=NULL, updated_at=? WHERE task_id=?",
                (now_iso, task_id),
            )
            self._append_event(
                conn,
                event_type="task.unfrozen",
                source=actor,
                task_id=task_id,
                payload_summary={"reason": clean_reason},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._task_dict(updated)

    def get_attempt(self, attempt_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise EngineError(404, "NOT_FOUND", f"attempt not found: {attempt_id}")
        return self._attempt_dict(row)

    def list_attempts(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM attempts"
        params: list[Any] = []
        if task_id is not None:
            query += " WHERE task_id = ?"
            params.append(task_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._attempt_dict(r) for r in rows]

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        if row is None:
            raise EngineError(404, "NOT_FOUND", f"session not found: {session_id}")
        return dict(row)

    def list_pool_states(self) -> list[dict[str, Any]]:
        now = self._now()
        with self._lock:
            rows = self._conn.execute("SELECT pool_id FROM pool_states WHERE pool_id != 'dot' ORDER BY pool_id").fetchall()
            return [self._effective_pool_state(self._conn, str(r["pool_id"]), now) for r in rows]

    def list_overrides(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM audit_overrides"
        params: list[Any] = []
        if task_id is not None:
            query += " WHERE task_id = ?"
            params.append(task_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def list_approvals(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM approvals"
        params: list[Any] = []
        if task_id is not None:
            query += " WHERE task_id = ?"
            params.append(task_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def reopen_verified_task(
        self, *, actor: str, task_id: str, reason: str,
        attempt_id: str | None = None, commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Reopen a VERIFIED task to OPEN for a fresh attempt, invalidating prior verification binding."""
        if actor != "owner":
            self._audit_rejection(code="AUTH_FAILED", detail="only owner can reopen verified task", source=actor, task_id=task_id)
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可重开已验证任务")
        clean_reason = _clean_text(reason, "reason", max_len=500)
        with self._tx() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None:
                raise EngineError(404, "NOT_FOUND", "task not found")
            if task["status"] != "VERIFIED":
                raise EngineError(409, "INVALID_STATE", f"only VERIFIED tasks can be reopened, got {task['status']}")
            if task["active_attempt_id"]:
                raise EngineError(409, "ATTEMPT_IN_FLIGHT", "cannot reopen during an active review")
            review = self.review_constraints(task)
            if (review["rejected"] or review["executor"] or attempt_id is not None or commit_sha is not None) and (
                attempt_id != task["verified_attempt_id"] or commit_sha != task["verified_commit_sha"]
            ):
                raise EngineError(409, "STALE_REWORK", "return requires the current verified attempt and SHA")
            rework_executor = review["executor"] if not review["passed"] else None
            if review["rejected"]:
                rework_executor = self.get_attempt(task["verified_attempt_id"])["model_id"]
            self._return_candidate(conn, task, actor, clean_reason, rework_executor)
            updated = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._task_dict(updated)

    def rework_feedback(self, task_id, attempt_id):
        with self._lock:
            prior = self._last_return(self._conn, task_id)
            qa_id = prior.get("review_attempt_id")
            if not qa_id or self.get_task(task_id)["active_attempt_id"] != attempt_id:
                return None
            row = self._conn.execute(
                "SELECT payload_summary FROM events WHERE task_id=? AND attempt_id=? AND event_type='qa.failed'",
                (task_id, qa_id),
            ).fetchone()
            if row:
                findings = json.loads(row[0]).get("findings", [])
                return {"rejected_sha": prior["invalidated_commit_sha"],
                        "findings": [x[:500] for x in findings if isinstance(x, str)][:8]}
            return None

    def rework_context(self, task_id, qa_id):
        """Resolve a single automatic return from committed records, never request fields."""
        with self._lock:
            conn = self._conn
            info = self._last_return(conn, task_id)
            if not qa_id or info.get("review_attempt_id") != qa_id:
                raise EngineError(409, "STALE_REWORK", "当前退回已失效")
            original = self.get_attempt(info["invalidated_attempt_id"])
            sess = self._writer_binding(conn, original)
            event = conn.execute(
                "SELECT payload_summary FROM events WHERE attempt_id=? AND event_type='attempt.dispatched'",
                (original["attempt_id"],),
            ).fetchone()
            prior = json.loads(event[0]) if event else {}
            if (not sess or sess["status"] != "ACTIVE" or (sess["token_expires_at"] or 0) <= self._now()
                    or not prior.get("task_kind") or prior.get("rework_from") or original["override_id"]
                    or original["model_id"] != "gemini-neon" or original["status"] != "VERIFIED"):
                raise EngineError(409, "MANUAL_REWORK_REQUIRED", "原会话、派单计划或自动退回次数不满足")
            return original, sess["external_session_ref"], prior["task_kind"]

    def _return_candidate(self, conn, task, actor, reason, executor, reviewer_attempt=None):
        # Called in the same transaction as the accepted rejection or explicit Owner reopen.
        task_id = task["task_id"]
        changed = conn.execute(
            "UPDATE tasks SET status='OPEN', verified_attempt_id=NULL, verified_commit_sha=NULL, "
            "verified_evidence_ref=NULL, updated_at=? WHERE task_id=? AND status='VERIFIED' "
            "AND active_attempt_id IS NULL AND verified_attempt_id=? AND verified_commit_sha=?",
            (self._now_iso(), task_id, task["verified_attempt_id"], task["verified_commit_sha"]),
        )
        if changed.rowcount != 1:
            raise EngineError(409, "STALE_REWORK", "当前候选已改变")
        info = {"reason": reason, "invalidated_attempt_id": task["verified_attempt_id"],
                "invalidated_commit_sha": task["verified_commit_sha"], "rework_executor": executor,
                "review_attempt_id": reviewer_attempt}
        self._append_event(conn, event_type="task.reopened", source=actor, task_id=task_id,
                           attempt_id=reviewer_attempt, payload_summary=info)
        return info

    # --------------------------------------- Parameter Audit & Shared Handoffs

    def record_attempt_param_evidence(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        observed_model: str | None = None,
        observed_effort: str | None = None,
        observed_provider: str = "",
        evidence_ref: str = "",
        source: str = "client_evidence",
        writer_token: str | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Record trusted client-observed model/effort for a dispatch (unverifiable fields stay UNKNOWN)."""
        clean_did = _clean_text(dispatch_id, "dispatch_id", max_len=128)
        clean_prov = _clean_text(observed_provider, "observed_provider", required=False, max_len=128)
        clean_ref = _clean_text(evidence_ref, "evidence_ref", required=False, max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                (attempt_id, clean_did),
            ).fetchone()
            writer = None
            if writer_token is not None or source in ("bridge_client", "antigravity-8766") or self._writer_binding(conn, att):
                writer = self._authenticate_writer(conn, att, task_id, session_id, writer_token,
                                                   [observed_model, observed_effort, clean_prov, clean_ref])
                self._require_live_writer(conn, att)
                source = writer["client"]
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt/dispatch_id not found")
            verdict = evaluate_param_verification(
                requested_model=str(att["model_id"]),
                requested_effort=str(att["effort"]),
                observed_model=observed_model,
                observed_effort=observed_effort,
            )
            if att["pool_id"] == "deepseek":
                provider = (clean_prov or "").lower()
                verdict["expected_provider"] = DSH_EXECUTION_PROVIDER
                verdict["provider_matched"] = (
                    None if provider in ("", "unknown") else provider == DSH_EXECUTION_PROVIDER
                )
                if verdict["provider_matched"] is False:
                    verdict["status"] = "MISMATCH"
                elif verdict["provider_matched"] is None and verdict["status"] == "MATCHED":
                    verdict["status"] = "UNKNOWN"
            conn.execute(
                """
                UPDATE attempts
                SET observed_model=?, observed_effort=?, observed_provider=?,
                    param_verification_status=?, param_evidence_ref=?, updated_at=?
                WHERE attempt_id=?
                """,
                (
                    verdict["observed_model"],
                    verdict["observed_effort"],
                    clean_prov,
                    verdict["status"],
                    clean_ref,
                    now_iso,
                    attempt_id,
                ),
            )
            self._append_event(
                conn,
                event_type="attempt.params_verified",
                source=source,
                task_id=att["task_id"],
                attempt_id=attempt_id,
                session_id=att["session_id"],
                dispatch_id=clean_did,
                evidence_ref=clean_ref or None,
                payload_summary={
                    "client_entrypoint": att["client_entrypoint"],
                    "observed_provider": clean_prov,
                    **({"writer": writer} if writer else {}),
                    **verdict,
                },
            )
            updated = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return {"attempt": self._attempt_dict(updated), "param_verification": verdict}

    def get_handoff(self, handoff_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
        if row is None:
            raise EngineError(404, "NOT_FOUND", f"handoff not found: {handoff_id}")
        return self._handoff_dict(row)

    def list_handoffs(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM handoffs"
        params: list[Any] = []
        if task_id is not None:
            query += " WHERE task_id = ?"
            params.append(task_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._handoff_dict(r) for r in rows]

    def request_handoff(
        self,
        *,
        actor: str,
        task_id: str,
        from_attempt_id: str,
        trigger_reason: str,
        next_step: str,
        trigger_detail: str = "",
        verified_progress: list[str] | None = None,
        evidence_refs: list[str] | None = None,
        todos: list[str] | None = None,
        constraints: list[str] | None = None,
        workspace_path: str = "",
        candidate_commit_sha: str = "",
        requested_model: str = "",
        requested_effort: str | None = None,
        requested_client_entrypoint: str = "",
    ) -> dict[str, Any]:
        """Initiate a verifiable session handoff with safe-checkpoint & single-writer lease guard."""
        if actor not in ("owner", "leader", "scheduler"):
            self._audit_rejection(code="AUTH_FAILED", detail="unauthorized handoff requester", source=actor, task_id=task_id)
            raise EngineError(403, "AUTH_FAILED", "无权发起新会话交接")

        try:
            assert_no_private_thought_fields(
                {
                    "trigger_detail": trigger_detail,
                    "verified_progress": verified_progress or [],
                    "evidence_refs": evidence_refs or [],
                    "todos": todos or [],
                    "constraints": constraints or [],
                    "next_step": next_step,
                }
            )
        except ValueError as exc:
            msg = str(exc)
            code = msg.split(":", 1)[0]
            self._audit_rejection(code=code, detail=msg, source=actor, task_id=task_id, attempt_id=from_attempt_id)
            raise EngineError(422, code, msg) from exc

        clean_reason = (trigger_reason or "").strip().upper()
        if clean_reason not in HANDOFF_TRIGGER_REASONS:
            raise EngineError(422, "INVALID_HANDOFF_REASON", f"不支持的交接触发原因：{trigger_reason}")

        clean_req_model = _clean_text(requested_model, "requested_model", required=False, max_len=64)
        clean_req_effort = _clean_text(requested_effort, "requested_effort", required=False, max_len=32) if requested_effort else ""
        clean_entrypoint = _clean_text(requested_client_entrypoint, "requested_client_entrypoint", required=False, max_len=64)

        resolved_model_id = ""
        resolved_effort = ""
        if clean_req_model:
            prof = self.profiles.get(clean_req_model)
            if prof is None:
                raise EngineError(422, "MODEL_UNKNOWN", f"未知模型：{clean_req_model}")
            if prof.status == "PAUSED":
                raise EngineError(403, "MODEL_PAUSED", f"模型 {prof.model_id} 处于 PAUSED 状态，禁止交接至此模型")
            resolved_model_id = prof.model_id
            resolved_effort = (clean_req_effort or prof.default_effort).strip().lower()
            if resolved_effort not in prof.supported_efforts:
                raise EngineError(
                    422,
                    "UNSUPPORTED_EFFORT",
                    f"模型 {prof.model_id} 不支持档位 {resolved_effort}（允许：{list(prof.supported_efforts)}）",
                )

        if clean_entrypoint:
            req_caps: tuple[str, ...] = ("new_session",)
            if resolved_model_id:
                req_caps = (*req_caps, "select_model")
            if clean_req_effort:
                req_caps = (*req_caps, "select_effort")
            try:
                validate_client_entrypoint(
                    clean_entrypoint,
                    required_capabilities=req_caps,
                    model_id=resolved_model_id or None,
                    effort=resolved_effort if clean_req_effort else None,
                )
            except ValueError as exc:
                msg = str(exc)
                code = msg.split(":", 1)[0]
                status = 403 if code == "CAPABILITY_UNSUPPORTED" else 422
                self._audit_rejection(code=code, detail=msg, source=actor, task_id=task_id, attempt_id=from_attempt_id)
                raise EngineError(status, code, msg) from exc

        handoff_id = f"ho-{uuid4().hex[:24]}"
        with self._attempt_lock(from_attempt_id), self._tx() as conn:
            now_iso = self._now_iso()
            task_row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task_row is None:
                raise EngineError(404, "NOT_FOUND", f"task not found: {task_id}")
            if task_row["status"] in ("MERGED", "CLOSED"):
                raise EngineError(409, "INVALID_STATE", f"task is terminal ({task_row['status']}), cannot handoff")
            from_att_row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND task_id=?",
                (from_attempt_id, task_id),
            ).fetchone()
            if from_att_row is None:
                raise EngineError(404, "NOT_FOUND", f"from_attempt not found for task: {from_attempt_id}")

            existing_open = conn.execute(
                "SELECT handoff_id, status FROM handoffs WHERE task_id=? AND status IN ('PENDING_RECONCILE', 'READY')",
                (task_id,),
            ).fetchone()
            if existing_open is not None:
                raise EngineError(
                    409,
                    "HANDOFF_ALREADY_OPEN",
                    f"task already has an open handoff ({existing_open['handoff_id']} / {existing_open['status']})",
                )

            from_ext_ref = ""
            if from_att_row["session_id"]:
                srow = conn.execute(
                    "SELECT external_session_ref FROM sessions WHERE session_id=?",
                    (from_att_row["session_id"],),
                ).fetchone()
                if srow is not None:
                    from_ext_ref = str(srow["external_session_ref"] or "")

            pub_events = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT seq, event_id, event_type, created_at, evidence_ref
                    FROM events WHERE task_id=? ORDER BY seq ASC LIMIT 50
                    """,
                    (task_id,),
                ).fetchall()
            ]
            task_dict = self._task_dict(task_row)
            from_att_dict = self._attempt_dict(from_att_row)

            eff_model = resolved_model_id or str(from_att_row["model_id"])
            eff_effort = resolved_effort or str(from_att_row["effort"])
            eff_workspace = (workspace_path or str(from_att_row["workspace_path"] or "")).strip()
            eff_candidate = (
                candidate_commit_sha
                or str(from_att_row["commit_sha"] or "")
                or str(task_row["verified_commit_sha"] or "")
            ).strip()

            try:
                packet, packet_sha = build_handoff_packet(
                    task=task_dict,
                    from_attempt=from_att_dict,
                    from_external_session_ref=from_ext_ref,
                    trigger_reason=clean_reason,
                    trigger_detail=trigger_detail,
                    workspace_path=eff_workspace,
                    candidate_commit_sha=eff_candidate,
                    verified_progress=verified_progress,
                    evidence_refs=evidence_refs,
                    public_event_refs=pub_events,
                    todos=todos,
                    constraints=constraints,
                    next_step=next_step,
                )
            except ValueError as exc:
                msg = str(exc)
                code = msg.split(":", 1)[0]
                raise EngineError(422, code, msg) from exc

            in_flight = from_att_row["status"] in ACTIVE_ATTEMPT_STATUSES or task_row["active_attempt_id"] == from_attempt_id
            if in_flight:
                if from_att_row["status"] in ("QUEUED", "DISPATCHING", "RUNNING"):
                    conn.execute(
                        "UPDATE attempts SET status='RECONCILING', cancel_requested=1, updated_at=? WHERE attempt_id=?",
                        (now_iso, from_attempt_id),
                    )
                handoff_status = "PENDING_RECONCILE"
                event_type = "handoff.pending_reconcile"
            else:
                handoff_status = "READY"
                event_type = "handoff.ready"

            conn.execute(
                """
                INSERT INTO handoffs(
                    handoff_id, task_id, from_attempt_id, from_session_id, from_external_session_ref,
                    trigger_reason, status, requested_model, requested_effort, requested_client_entrypoint,
                    workspace_path, candidate_commit_sha, packet_json, packet_sha256,
                    created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    handoff_id,
                    task_id,
                    from_attempt_id,
                    from_att_row["session_id"],
                    from_ext_ref,
                    clean_reason,
                    handoff_status,
                    eff_model,
                    eff_effort,
                    clean_entrypoint,
                    eff_workspace,
                    eff_candidate,
                    json.dumps(packet, ensure_ascii=False),
                    packet_sha,
                    actor,
                    now_iso,
                    now_iso,
                ),
            )
            self._append_event(
                conn,
                event_type=event_type,
                source=actor,
                task_id=task_id,
                attempt_id=from_attempt_id,
                session_id=from_att_row["session_id"],
                payload_summary={
                    "handoff_id": handoff_id,
                    "status": handoff_status,
                    "trigger_reason": clean_reason,
                    "requested_model": eff_model,
                    "requested_effort": eff_effort,
                    "requested_client_entrypoint": clean_entrypoint,
                    "packet_sha256": packet_sha,
                    "lease_held_until_reconciled": in_flight,
                },
            )
            created = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            att_after = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (from_attempt_id,)).fetchone()
        return {
            "handoff": self._handoff_dict(created),
            "from_attempt": self._attempt_dict(att_after),
        }

    def issue_runner_stop_credential(
        self,
        *,
        adapter_id: str,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        ttl_seconds: float = 3600.0,
    ) -> dict[str, Any]:
        """Internal platform-only API issuing a scoped stop-attestation credential for a supervised runner."""
        clean_adapter = _clean_text(adapter_id, "adapter_id", max_len=64)
        if clean_adapter not in TRUSTED_STOP_SOURCES:
            self._audit_rejection(
                code="UNTRUSTED_STOP_SOURCE",
                detail=f"untrusted adapter_id for runner stop credential: {clean_adapter}",
                source=clean_adapter,
                task_id=task_id,
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
            )
            raise EngineError(403, "UNTRUSTED_STOP_SOURCE", f"来源 {clean_adapter} 无权签发停写适配器凭据")
        clean_did = _clean_text(dispatch_id, "dispatch_id", max_len=128)
        if ttl_seconds <= 0 or ttl_seconds > 86400:
            raise EngineError(422, "INVALID_REQUEST", "ttl_seconds must be within (0, 86400]")

        now = self._now()
        now_iso = _iso_from_ts(now)
        expires_at = now + float(ttl_seconds)
        cred_id = f"rsc-{uuid4().hex[:24]}"
        adapter_token = f"meow_adapter_{secrets.token_urlsafe(32)}"
        token_hash = hashlib.sha256(adapter_token.encode("utf-8")).hexdigest()

        with self._tx() as conn:
            att = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id=? AND task_id=? AND dispatch_id=?",
                (attempt_id, task_id, clean_did),
            ).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "attempt not found for runner stop credential scope")
            conn.execute(
                """
                INSERT INTO runner_stop_credentials(
                    credential_id, adapter_id, task_id, attempt_id, dispatch_id,
                    token_hash, expires_at, revoked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (cred_id, clean_adapter, task_id, attempt_id, clean_did, token_hash, expires_at, now_iso),
            )
            self._append_event(
                conn,
                event_type="attempt.stop_credential_issued",
                source=clean_adapter,
                task_id=task_id,
                attempt_id=attempt_id,
                session_id=att["session_id"],
                dispatch_id=clean_did,
                payload_summary={
                    "credential_id": cred_id,
                    "adapter_id": clean_adapter,
                    "expires_at": expires_at,
                },
            )
        return {
            "credential_id": cred_id,
            "adapter_id": clean_adapter,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "dispatch_id": clean_did,
            "adapter_token": adapter_token,
            "expires_at": expires_at,
        }

    def record_attempt_stop_confirmation(
        self,
        *,
        attempt_id: str,
        dispatch_id: str,
        client_state: str,
        evidence_ref: str,
        adapter_token: str,
    ) -> dict[str, Any]:
        """Record a platform-verified runner stop confirmation; adapter identity is derived strictly from `adapter_token`."""
        clean_did = _clean_text(dispatch_id, "dispatch_id", max_len=128)
        clean_state = _clean_text(client_state, "client_state", max_len=32).upper()
        clean_ev = _clean_text(evidence_ref, "evidence_ref", max_len=500)
        supplied_tok = (adapter_token or "").strip()
        now = self._now()

        if not supplied_tok:
            self._audit_rejection(
                code="ADAPTER_AUTH_REQUIRED",
                detail="missing dedicated runner adapter stop credential",
                source="unauthenticated",
                attempt_id=attempt_id,
                dispatch_id=clean_did,
            )
            raise EngineError(
                403,
                "ADAPTER_AUTH_REQUIRED",
                "停写确认必须使用受平台签发的独立适配器凭据；普通 Bearer、浏览器会话及原会话令牌均不可签发停写证明",
            )

        supplied_hash = hashlib.sha256(supplied_tok.encode("utf-8")).hexdigest()
        reject_audit: tuple[int, str, str, str, str | None, str] | None = None
        result_payload: dict[str, Any] | None = None
        with self._tx() as conn:
            cred = conn.execute(
                "SELECT * FROM runner_stop_credentials WHERE token_hash=?",
                (supplied_hash,),
            ).fetchone()
            if (
                cred is None
                or not secrets.compare_digest(supplied_hash, str(cred["token_hash"]))
                or cred["revoked_at"] is not None
                or float(cred["expires_at"]) <= now
                or str(cred["adapter_id"]) not in TRUSTED_STOP_SOURCES
            ):
                reject_audit = (
                    403,
                    "ADAPTER_AUTH_REQUIRED",
                    "独立适配器停写凭据无效、已过期或不属于受信任适配器；拒绝由普通 Bearer/原会话令牌自签停写证明",
                    "untrusted_caller",
                    None,
                    "invalid, expired, or non-adapter stop credential rejected",
                )
            else:
                verified_adapter = str(cred["adapter_id"])
                cred_id = str(cred["credential_id"])

                att = conn.execute(
                    "SELECT * FROM attempts WHERE attempt_id=? AND dispatch_id=?",
                    (attempt_id, clean_did),
                ).fetchone()
                if att is None:
                    raise EngineError(404, "NOT_FOUND", "attempt/dispatch_id not found")

                # Enforce strict (task_id, attempt_id, dispatch_id) scope match for BOTH bound and unbound attempts!
                if (
                    str(cred["task_id"]) != str(att["task_id"])
                    or str(cred["attempt_id"]) != str(att["attempt_id"])
                    or str(cred["dispatch_id"]) != str(att["dispatch_id"])
                ):
                    reject_audit = (
                        403,
                        "ADAPTER_SCOPE_MISMATCH",
                        "适配器停写凭据与目标 (task_id, attempt_id, dispatch_id) 范围不匹配",
                        verified_adapter,
                        str(att["task_id"]),
                        (
                            f"adapter credential {cred_id} scoped to ({cred['task_id']}, {cred['attempt_id']}, {cred['dispatch_id']}) "
                            f"rejected for ({att['task_id']}, {attempt_id}, {clean_did})"
                        ),
                    )
                elif clean_state != "STOPPED":
                    ev_id = self._append_event(
                        conn,
                        event_type="attempt.stop_unconfirmed",
                        source=verified_adapter,
                        task_id=att["task_id"],
                        attempt_id=attempt_id,
                        session_id=att["session_id"],
                        dispatch_id=clean_did,
                        evidence_ref=clean_ev,
                        payload_summary={
                            "client_state": clean_state,
                            "verified_by": verified_adapter,
                            "credential_id": cred_id,
                        },
                    )
                    result_payload = {
                        "confirmed": False,
                        "client_state": clean_state,
                        "stop_evidence_event_id": None,
                        "audit_event_id": ev_id,
                        "verified_by": verified_adapter,
                        "credential_id": cred_id,
                    }
                else:
                    ev_id = self._append_event(
                        conn,
                        event_type="attempt.stop_confirmed",
                        source=verified_adapter,
                        task_id=att["task_id"],
                        attempt_id=attempt_id,
                        session_id=att["session_id"],
                        dispatch_id=clean_did,
                        evidence_ref=clean_ev,
                        payload_summary={
                            "client_state": "STOPPED",
                            "verified_by": verified_adapter,
                            "credential_id": cred_id,
                            "evidence_ref": clean_ev,
                        },
                    )
                    # Persist the Owner's explicit request across disconnects/restarts. Validate in
                    # the same transaction that consumes the proof and releases the writer slot.
                    if att["cancel_requested"] and att["status"] not in TERMINAL_ATTEMPT_STATUSES:
                        release = conn.execute(
                            "SELECT payload_summary FROM events WHERE task_id=? AND attempt_id=? AND dispatch_id=? "
                            "AND event_type='attempt.cancel_requested' AND source='owner' "
                            "AND json_extract(payload_summary,'$.release_after_stop')=1 ORDER BY seq DESC LIMIT 1",
                            (att["task_id"], attempt_id, clean_did),
                        ).fetchone()
                        proof = self._current_stop_proof(conn, att, event_id=ev_id) if release else None
                        if proof:
                            reason = json.loads(release["payload_summary"])["reason"]
                            self._finish_cancel_tx(conn, att, reason, verified_adapter, "trusted_adapter_stop_event", proof)
                    result_payload = {
                        "confirmed": True,
                        "client_state": "STOPPED",
                        "stop_evidence_event_id": ev_id,
                        "credential_id": cred_id,
                        "task_id": str(att["task_id"]),
                        "attempt_id": attempt_id,
                        "dispatch_id": clean_did,
                        "session_id": str(att["session_id"] or "").strip() or None,
                        "verified_by": verified_adapter,
                        "evidence_ref": clean_ev,
                    }

        if reject_audit is not None:
            status_code, code, user_msg, src, tid, detail = reject_audit
            self._audit_rejection(
                code=code,
                detail=detail,
                source=src,
                task_id=tid,
                attempt_id=attempt_id,
                dispatch_id=clean_did,
            )
            raise EngineError(status_code, code, user_msg)
        assert result_payload is not None
        return result_payload

    def reconcile_handoff_source(
        self,
        *,
        actor: str,
        handoff_id: str,
        resolution: str = "CANCELLED_SAFE_CHECKPOINT",
        reason: str = "original attempt reconciled at safe checkpoint",
        candidate_commit_sha: str = "",
        evidence_ref: str = "",
        stop_evidence_event_id: str = "",
    ) -> dict[str, Any]:
        """Mark handoff READY ONLY from engine terminal state OR a server-stored trusted `attempt.stop_confirmed` event."""
        if actor not in ("owner", "leader", "scheduler"):
            raise EngineError(403, "AUTH_FAILED", "无权对账交接原 Attempt")
        clean_res = (resolution or "").strip().upper()
        if clean_res not in ("CANCELLED_SAFE_CHECKPOINT", "TERMINATED_FAILED"):
            raise EngineError(422, "INVALID_REQUEST", f"不支持的对账结论：{resolution}")
        target_att_status = "FAILED" if clean_res == "TERMINATED_FAILED" else "CANCELLED"
        clean_reason = _clean_text(reason, "reason", max_len=500)
        clean_ev_id = _clean_text(stop_evidence_event_id, "stop_evidence_event_id", required=False, max_len=128)
        now_iso = self._now_iso()

        blocked_info: tuple[int, str, str, str, str] | None = None
        with self._tx() as conn:
            ho = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if ho is None:
                raise EngineError(404, "NOT_FOUND", f"handoff not found: {handoff_id}")

            from_att_id = str(ho["from_attempt_id"])
            att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (from_att_id,)).fetchone()
            if att is None:
                raise EngineError(404, "NOT_FOUND", "source attempt missing")

            if ho["status"] == "READY" and att["status"] in TERMINAL_ATTEMPT_STATUSES:
                return {
                    "outcome": "ALREADY_READY",
                    "handoff": self._handoff_dict(ho),
                    "from_attempt": self._attempt_dict(att),
                }
            if ho["status"] != "PENDING_RECONCILE":
                raise EngineError(409, "INVALID_STATE", f"handoff status is {ho['status']}, not PENDING_RECONCILE")

            # STRICT SERVER-AUTHORITATIVE STOP PROOF:
            # Never trust caller-submitted STOPPED claims; read ONLY engine terminal state or
            # a server-stored trusted `attempt.stop_confirmed` event matching (task, attempt, dispatch, session).
            verified_stop: dict[str, Any] | None = None
            if att["status"] in TERMINAL_ATTEMPT_STATUSES:
                verified_stop = {
                    "basis": "engine_terminal_state",
                    "attempt_id": from_att_id,
                    "dispatch_id": str(att["dispatch_id"]),
                    "session_id": att["session_id"],
                    "client_state": "STOPPED",
                    "terminal_status": str(att["status"]),
                }
            else:
                ev_row = self._current_stop_proof(conn, att, event_id=clean_ev_id)
                if ev_row is None:
                    detail = (
                        f"原 Attempt {from_att_id} 尚未达到可信终态（当前 {att['status']}），"
                        f"且服务端事件表中无匹配原 (attempt_id, dispatch_id, session_id) 的可信停写确认事件"
                        f"（stop_evidence_event_id={clean_ev_id or 'NONE'}）；保持 PENDING_RECONCILE 与原写租约，拒绝释放。"
                    )
                    self._append_event(
                        conn,
                        event_type="handoff.reconcile_blocked",
                        source=actor,
                        task_id=ho["task_id"],
                        attempt_id=from_att_id,
                        session_id=ho["from_session_id"],
                        dispatch_id=str(att["dispatch_id"]),
                        payload_summary={
                            "handoff_id": handoff_id,
                            "code": "SOURCE_STOP_UNCONFIRMED",
                            "attempt_status": str(att["status"]),
                            "stop_evidence_event_id": clean_ev_id or None,
                            "lease_preserved": True,
                        },
                    )
                    blocked_info = (409, "SOURCE_STOP_UNCONFIRMED", detail, str(ho["task_id"]), str(att["dispatch_id"]))
                else:
                    verified_stop = {
                        "basis": "trusted_adapter_stop_event",
                        "stop_evidence_event_id": str(ev_row["event_id"]),
                        "attempt_id": from_att_id,
                        "dispatch_id": str(att["dispatch_id"]),
                        "session_id": att["session_id"],
                        "client_state": "STOPPED",
                        "verified_by": str(ev_row["source"]),
                        "evidence_ref": str(ev_row["evidence_ref"]),
                    }

            if blocked_info is None:
                new_sha = (candidate_commit_sha or str(ho["candidate_commit_sha"] or "") or str(att["commit_sha"] or "")).strip()
                stop_ev = (verified_stop or {}).get("evidence_ref", "")
                new_ev = (evidence_ref or stop_ev or str(att["evidence_ref"] or "")).strip()
                if att["status"] not in TERMINAL_ATTEMPT_STATUSES:
                    conn.execute(
                        """
                        UPDATE attempts
                        SET status=?, failure_reason=?, commit_sha=COALESCE(NULLIF(?, ''), commit_sha),
                            evidence_ref=COALESCE(NULLIF(?, ''), evidence_ref), updated_at=?
                        WHERE attempt_id=?
                        """,
                        (target_att_status, clean_reason, new_sha, new_ev, now_iso, from_att_id),
                    )
                conn.execute(
                    "UPDATE tasks SET active_attempt_id=NULL, updated_at=? WHERE task_id=? AND active_attempt_id=?",
                    (now_iso, ho["task_id"], from_att_id),
                )

                packet = json.loads(ho["packet_json"] or "{}")
                if new_sha:
                    packet["candidate_commit_sha"] = new_sha
                if new_ev and new_ev not in packet.get("evidence_refs", []):
                    packet.setdefault("evidence_refs", []).append(new_ev)
                packet["reconciled_resolution"] = clean_res
                packet["stop_confirmation"] = verified_stop
                packet_sha = _canonical_hash(packet)

                conn.execute(
                    """
                    UPDATE handoffs
                    SET status='READY', candidate_commit_sha=?, packet_json=?, packet_sha256=?, updated_at=?
                    WHERE handoff_id=?
                    """,
                    (new_sha, json.dumps(packet, ensure_ascii=False), packet_sha, now_iso, handoff_id),
                )
                self._append_event(
                    conn,
                    event_type="handoff.reconciled",
                    source=actor,
                    task_id=ho["task_id"],
                    attempt_id=from_att_id,
                    session_id=ho["from_session_id"],
                    dispatch_id=str(att["dispatch_id"]),
                    evidence_ref=new_ev or None,
                    payload_summary={
                        "handoff_id": handoff_id,
                        "resolution": clean_res,
                        "from_attempt_terminal_status": target_att_status if att["status"] not in TERMINAL_ATTEMPT_STATUSES else str(att["status"]),
                        "stop_verification": verified_stop,
                        "candidate_commit_sha": new_sha,
                        "packet_sha256": packet_sha,
                    },
                )
                updated_ho = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
                updated_att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (from_att_id,)).fetchone()
                return {
                    "outcome": "RECONCILED",
                    "handoff": self._handoff_dict(updated_ho),
                    "from_attempt": self._attempt_dict(updated_att),
                }

        st, cd, dt, tid_audit, did_audit = blocked_info
        self._audit_rejection(code=cd, detail=dt, source=actor, task_id=tid_audit, dispatch_id=did_audit)
        raise EngineError(st, cd, dt)

    def resume_handoff(
        self,
        *,
        actor: str,
        handoff_id: str,
        dispatch_id: str,
        confirmed_repo_sha: str,
        model: str | None = None,
        effort: str | None = None,
        client_entrypoint: str | None = None,
        workspace_path: str | None = None,
        lease_seconds: float = 300.0,
        override_id: str | None = None,
        to_session_id: str | None = None,
        to_external_session_ref: str = "",
        require_new_session: bool = True,
        allow_standby_model: bool = False,
        leader_binding_id: str | None = None,
        leader_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Resume a READY handoff into a new session/attempt after re-checking gates and repo SHA."""
        if actor not in ("owner", "leader", "scheduler"):
            self._audit_rejection(code="AUTH_FAILED", detail="unauthorized handoff resumer", source=actor, dispatch_id=dispatch_id)
            raise EngineError(403, "AUTH_FAILED", "无权恢复交接会话")

        clean_did = _clean_text(dispatch_id, "dispatch_id", max_len=128)
        clean_confirmed_sha = _clean_text(confirmed_repo_sha, "confirmed_repo_sha", max_len=64)
        if lease_seconds <= 0:
            raise EngineError(422, "INVALID_REQUEST", "lease_seconds must be positive")

        reject_info: tuple[int, str, str] | None = None
        task_id_for_audit: str | None = None

        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            if actor == "leader":
                self._verify_leader_fencing_tx(
                    conn, binding_id=leader_binding_id, claimed_epoch=leader_epoch, now=now
                )
            ho = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if ho is None:
                raise EngineError(404, "NOT_FOUND", f"handoff not found: {handoff_id}")
            task_id = str(ho["task_id"])
            task_id_for_audit = task_id
            task_row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task_row is None:
                raise EngineError(404, "NOT_FOUND", f"task not found: {task_id}")

            target_model_raw = (model or str(ho["requested_model"] or "")).strip()
            target_effort_raw = (effort if effort is not None else str(ho["requested_effort"] or "")).strip() or None
            target_ep = (client_entrypoint if client_entrypoint is not None else str(ho["requested_client_entrypoint"] or "")).strip()
            eff_workspace = (workspace_path or str(ho["workspace_path"] or "")).strip() or None

            prof = self.profiles.get(target_model_raw)
            if prof is None:
                reject_info = (422, "MODEL_UNKNOWN", f"未知模型：{target_model_raw}")
            elif prof.status == "PAUSED":
                reject_info = (403, "MODEL_PAUSED", f"模型 {prof.model_id} 处于 PAUSED 状态，禁止切换或恢复")
            elif not allow_standby_model and (prof.model_id not in self.profiles.active_route_models or prof.status != "ACTIVE"):
                reject_info = (403, "ROUTE_NOT_ENABLED_IN_STAGE_1", f"模型 {prof.model_id} 当前未启用自动派单")
            else:
                resolved_effort = (target_effort_raw or prof.default_effort).strip().lower()
                if resolved_effort not in prof.supported_efforts:
                    reject_info = (
                        422,
                        "UNSUPPORTED_EFFORT",
                        f"模型 {prof.model_id} 不支持档位 {resolved_effort}（禁止静默降档）",
                    )

            if reject_info is None and prof.client_app == "chatgpt":
                if target_ep == "codex_cli_exec":
                    prof = replace(prof, pool="work_codex")
                else:
                    reject_info = (403, "QUOTA_NOT_GOVERNED", "普通 ChatGPT 对话没有受控额度池")

            if reject_info is None and target_ep:
                req_caps: tuple[str, ...] = ("new_session", "select_model")
                if target_effort_raw:
                    req_caps = (*req_caps, "select_effort")
                try:
                    validate_client_entrypoint(
                        target_ep,
                        required_capabilities=req_caps,
                        model_id=prof.model_id,
                        effort=resolved_effort if target_effort_raw else None,
                    )
                except ValueError as exc:
                    msg = str(exc)
                    code = msg.split(":", 1)[0]
                    reject_info = (403 if code == "CAPABILITY_UNSUPPORTED" else 422, code, msg)

            if reject_info is None:
                req_hash = _canonical_hash(
                    {
                        "handoff_id": handoff_id,
                        "task_id": task_id,
                        "model_id": prof.model_id,
                        "effort": resolved_effort,
                        "client_entrypoint": target_ep,
                        "workspace_path": eff_workspace or "",
                        "confirmed_repo_sha": clean_confirmed_sha,
                    }
                )
                existing_att = conn.execute("SELECT * FROM attempts WHERE dispatch_id=?", (clean_did,)).fetchone()
                if existing_att is not None:
                    if existing_att["request_hash"] == req_hash:
                        return {
                            "outcome": "ALREADY_ACCEPTED",
                            "handoff": self._handoff_dict(ho),
                            "attempt": self._attempt_dict(existing_att),
                        }
                    reject_info = (409, "IDEMPOTENCY_CONFLICT", "dispatch_id reused with different handoff resume payload")

            if reject_info is None:
                if ho["status"] == "PENDING_RECONCILE":
                    reject_info = (
                        409,
                        "HANDOFF_RECONCILE_REQUIRED",
                        "原 Attempt 尚未完成对账并释放写租约，禁止启动新会话并发写同一任务",
                    )
                elif ho["status"] != "READY":
                    reject_info = (409, "INVALID_STATE", f"handoff status is {ho['status']}, cannot resume")
                elif task_row["status"] != "OPEN":
                    reject_info = (409, "TASK_NOT_OPEN", f"task status is {task_row['status']}, cannot resume handoff")
                elif int(task_row["dispatch_frozen"]) == 1:
                    reject_info = (409, "DISPATCH_FROZEN", task_row["freeze_reason"] or "task dispatch is frozen")
                elif task_row["active_attempt_id"] is not None:
                    reject_info = (409, "ATTEMPT_IN_FLIGHT", "task still holds an active attempt lease; dual-session write forbidden")

            if reject_info is None:
                expected_sha = str(ho["candidate_commit_sha"] or "").strip() or str(task_row["base_sha"] or "").strip()
                if expected_sha and clean_confirmed_sha != expected_sha:
                    reject_info = (
                        409,
                        "HANDOFF_REPO_MISMATCH",
                        f"新会话确认的仓库 SHA ({clean_confirmed_sha}) 与交接包期望 ({expected_sha}) 不一致，拒绝继续",
                    )

            resolved_to_ext = (to_external_session_ref or "").strip()
            if reject_info is None and to_session_id is not None:
                srow = conn.execute("SELECT * FROM sessions WHERE session_id=?", (to_session_id,)).fetchone()
                if srow is None or srow["status"] != "ACTIVE":
                    reject_info = (403, "SESSION_MISMATCH", "target session missing or not ACTIVE")
                elif not resolved_to_ext:
                    resolved_to_ext = str(srow["external_session_ref"] or "")
            if reject_info is None and require_new_session:
                from_ext = str(ho["from_external_session_ref"] or "").strip()
                if from_ext and resolved_to_ext and resolved_to_ext == from_ext:
                    reject_info = (409, "HANDOFF_SAME_SESSION_FORBIDDEN", "新会话交接必须使用全新会话，禁止复用原会话")
                elif ho["from_session_id"] and to_session_id and to_session_id == ho["from_session_id"]:
                    reject_info = (409, "HANDOFF_SAME_SESSION_FORBIDDEN", "新会话交接必须绑定新 session_id")

            used_override_id: str | None = None
            if reject_info is None:
                pool = self._effective_pool_state(conn, prof.pool, now)
                eff_avail = pool["effective_availability"]
                if eff_avail == "COOLDOWN":
                    reject_info = (409, "QUOTA_COOLDOWN", f"pool {prof.pool} is in COOLDOWN")
                elif eff_avail == "EXHAUSTED":
                    reject_info = (409, "QUOTA_EXHAUSTED", f"pool {prof.pool} is EXHAUSTED")
                elif eff_avail == "UNKNOWN":
                    if self.require_attested_quota or not override_id:
                        code = "QUOTA_EXPIRED" if pool["expired"] else "QUOTA_UNKNOWN"
                        detail = "fresh verified quota required" if self.require_attested_quota else "Owner audit override required"
                        reject_info = (403, code, f"pool {prof.pool} is {code}; {detail}")
                    else:
                        ov = conn.execute("SELECT * FROM audit_overrides WHERE override_id=?", (override_id,)).fetchone()
                        if (
                            ov is None
                            or ov["consumed_at"] is not None
                            or ov["pool_id"] != prof.pool
                            or ov["task_id"] != task_id
                            or float(ov["expires_at"]) <= now
                        ):
                            reject_info = (403, "OVERRIDE_INVALID", "audit override missing, expired, mismatched, or already consumed")
                        else:
                            used_override_id = ov["override_id"]
                if reject_info is None and pool["in_use_slots"] >= pool["max_slots"]:
                    reject_info = (
                        409,
                        "SLOT_OCCUPIED",
                        f"pool {prof.pool} concurrency slots full ({pool['in_use_slots']}/{pool['max_slots']})",
                    )

            if reject_info is None:
                new_attempt_id = uuid4().hex
                conn.execute(
                    """
                    INSERT INTO attempts(
                        attempt_id, task_id, session_id, dispatch_id, request_hash,
                        pool_id, model_id, effort, status, cancel_requested,
                        workspace_path, lease_expires_at, infra_heartbeat_at,
                        override_id, client_entrypoint, handoff_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_attempt_id,
                        task_id,
                        to_session_id,
                        clean_did,
                        req_hash,
                        prof.pool,
                        prof.model_id,
                        resolved_effort,
                        eff_workspace,
                        now + float(lease_seconds),
                        now,
                        used_override_id,
                        target_ep,
                        handoff_id,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET active_attempt_id=?, updated_at=? WHERE task_id=?",
                    (new_attempt_id, now_iso, task_id),
                )
                if used_override_id is not None:
                    conn.execute(
                        "UPDATE audit_overrides SET consumed_at=?, consumed_attempt_id=? WHERE override_id=?",
                        (now_iso, new_attempt_id, used_override_id),
                    )
                conn.execute(
                    """
                    UPDATE handoffs
                    SET status='RESUMED', to_attempt_id=?, to_session_id=?, to_external_session_ref=?,
                        requested_model=?, requested_effort=?, requested_client_entrypoint=?,
                        workspace_path=?, repo_confirmed_sha=?, repo_confirmed_at=?, updated_at=?
                    WHERE handoff_id=?
                    """,
                    (
                        new_attempt_id,
                        to_session_id,
                        resolved_to_ext,
                        prof.model_id,
                        resolved_effort,
                        target_ep,
                        eff_workspace or "",
                        clean_confirmed_sha,
                        now_iso,
                        now_iso,
                        handoff_id,
                    ),
                )
                self._append_event(
                    conn,
                    event_type="handoff.resumed",
                    source=actor,
                    task_id=task_id,
                    attempt_id=new_attempt_id,
                    session_id=to_session_id,
                    dispatch_id=clean_did,
                    payload_summary={
                        "handoff_id": handoff_id,
                        "from_attempt_id": ho["from_attempt_id"],
                        "from_external_session_ref": ho["from_external_session_ref"],
                        "to_attempt_id": new_attempt_id,
                        "to_external_session_ref": resolved_to_ext,
                        "pool_id": prof.pool,
                        "model_id": prof.model_id,
                        "effort": resolved_effort,
                        "client_entrypoint": target_ep,
                        "workspace_path": eff_workspace or "",
                        "repo_confirmed_sha": clean_confirmed_sha,
                        "packet_sha256": ho["packet_sha256"],
                        "override_id": used_override_id,
                    },
                )
                resumed_ho = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
                created_att = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (new_attempt_id,)).fetchone()
                return {
                    "outcome": "ACCEPTED",
                    "handoff": self._handoff_dict(resumed_ho),
                    "attempt": self._attempt_dict(created_att),
                }

        st, cd, dt = reject_info
        self._audit_rejection(code=cd, detail=dt, source=actor, task_id=task_id_for_audit, dispatch_id=clean_did)
        raise EngineError(st, cd, dt)

    def cancel_handoff(self, *, actor: str, handoff_id: str, reason: str) -> dict[str, Any]:
        if actor not in ("owner", "leader", "scheduler"):
            raise EngineError(403, "AUTH_FAILED", "无权取消交接")
        clean_reason = _clean_text(reason, "reason", max_len=500)
        now_iso = self._now_iso()
        with self._tx() as conn:
            ho = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
            if ho is None:
                raise EngineError(404, "NOT_FOUND", f"handoff not found: {handoff_id}")
            if ho["status"] not in ("PENDING_RECONCILE", "READY"):
                raise EngineError(409, "INVALID_STATE", f"cannot cancel handoff in status {ho['status']}")
            conn.execute(
                "UPDATE handoffs SET status='CANCELLED', updated_at=? WHERE handoff_id=?",
                (now_iso, handoff_id),
            )
            self._append_event(
                conn,
                event_type="handoff.cancelled",
                source=actor,
                task_id=ho["task_id"],
                attempt_id=ho["from_attempt_id"],
                payload_summary={"handoff_id": handoff_id, "reason": clean_reason},
            )
            updated = conn.execute("SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)).fetchone()
        return self._handoff_dict(updated)

    # -------------------------------------------------------- Pipeline Outbox

    @staticmethod
    def _outbox_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        raw_payload = d.pop("payload_json", "{}")
        try:
            d["payload"] = json.loads(raw_payload) if raw_payload else {}
        except json.JSONDecodeError:
            d["payload"] = {}
        return d

    def enqueue_pipeline_event(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        event_type: str,
        idempotency_key: str,
        payload: dict[str, Any] | None = None,
        available_at: float | None = None,
        source: str = "scheduler",
    ) -> dict[str, Any]:
        clean_type = _clean_text(event_type, "event_type", max_len=64)
        clean_idem = _clean_text(idempotency_key, "idempotency_key", max_len=160)
        body = dict(payload or {})
        with self._tx() as conn:
            outbox_id, inserted = self._enqueue_outbox_with_flag(
                conn,
                task_id=task_id,
                attempt_id=attempt_id,
                event_type=clean_type,
                idempotency_key=clean_idem,
                payload=body,
                available_at=available_at,
            )
            if inserted and clean_type == "PIPELINE_ESCALATED":
                self._append_event(
                    conn,
                    event_type="pipeline.escalated",
                    source=source,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    payload_summary={
                        "reason": str(body.get("reason") or ""),
                        "code": str(body.get("code") or "ESCALATED"),
                        "stage": str(body.get("stage") or ""),
                    },
                )
            row = conn.execute("SELECT * FROM pipeline_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
        return self._outbox_dict(row)

    def claim_pending_outbox(self, *, limit: int = 10) -> list[dict[str, Any]]:
        now_ts = self._now()
        now_iso = _iso_from_ts(now_ts)
        safe_limit = max(1, min(int(limit), 100))
        claimed: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pipeline_outbox
                WHERE status='PENDING' AND available_at <= ?
                ORDER BY available_at ASC, created_at ASC
                LIMIT ?
                """,
                (now_ts, safe_limit),
            ).fetchall()
            for row in rows:
                cur = conn.execute(
                    """
                    UPDATE pipeline_outbox
                    SET status='PROCESSING', claim_version = claim_version + 1, updated_at=?
                    WHERE outbox_id=? AND status='PENDING'
                    """,
                    (now_iso, row["outbox_id"]),
                )
                if cur.rowcount == 1:
                    updated = conn.execute(
                        "SELECT * FROM pipeline_outbox WHERE outbox_id=?",
                        (row["outbox_id"],),
                    ).fetchone()
                    if updated is not None:
                        claimed.append(self._outbox_dict(updated))
        return claimed

    def reclaim_stale_processing_outbox(self, *, stale_after_seconds: float = 60.0) -> list[str]:
        now_ts = self._now()
        now_iso = _iso_from_ts(now_ts)
        reclaimed: list[str] = []
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT outbox_id, updated_at FROM pipeline_outbox WHERE status='PROCESSING'"
            ).fetchall()
            for row in rows:
                is_stale = stale_after_seconds <= 0.0
                if not is_stale:
                    try:
                        updated_dt = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
                        is_stale = (now_ts - updated_dt.timestamp()) >= stale_after_seconds
                    except ValueError:
                        is_stale = True
                if is_stale:
                    conn.execute(
                        """
                        UPDATE pipeline_outbox
                        SET status='PENDING', available_at=?, updated_at=?
                        WHERE outbox_id=? AND status='PROCESSING'
                        """,
                        (now_ts, now_iso, row["outbox_id"]),
                    )
                    reclaimed.append(str(row["outbox_id"]))
        return reclaimed

    def mark_outbox_done(self, outbox_id: str, *, claim_version: int) -> dict[str, Any] | None:
        now_iso = self._now_iso()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE pipeline_outbox
                SET status='DONE', last_error=NULL, updated_at=?
                WHERE outbox_id=? AND status='PROCESSING' AND claim_version=?
                """,
                (now_iso, outbox_id, int(claim_version)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM pipeline_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
            if row is not None:
                self._pending_notifications.append(
                    {
                        "kind": "outbox_done",
                        "outbox_id": outbox_id,
                        "event_type": row["event_type"],
                        "task_id": row["task_id"],
                        "attempt_id": row["attempt_id"],
                    }
                )
        return self._outbox_dict(row) if row is not None else None

    def mark_outbox_retry(
        self,
        outbox_id: str,
        *,
        error: str,
        delay_seconds: float = 3.0,
        max_retries: int = 5,
        claim_version: int,
    ) -> dict[str, Any] | None:
        now_ts = self._now()
        now_iso = _iso_from_ts(now_ts)
        clean_err = str(error or "unknown error")[:500]
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM pipeline_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
            if row is None or row["status"] != "PROCESSING":
                return None
            if int(row["claim_version"]) != int(claim_version):
                return None
            new_retries = int(row["retry_count"]) + 1
            where_clause = "WHERE outbox_id=? AND status='PROCESSING' AND claim_version=?"
            where_args: list[Any] = [outbox_id, int(claim_version)]
            is_dead = new_retries >= max(1, int(max_retries))
            if is_dead:
                cur = conn.execute(
                    f"""
                    UPDATE pipeline_outbox
                    SET status='DEAD_LETTER', retry_count=?, last_error=?, updated_at=?
                    {where_clause}
                    """,
                    (new_retries, clean_err, now_iso, *where_args),
                )
            else:
                backoff = max(0.2, float(delay_seconds)) * (2 ** min(new_retries - 1, 4))
                cur = conn.execute(
                    f"""
                    UPDATE pipeline_outbox
                    SET status='PENDING', retry_count=?, last_error=?, available_at=?, updated_at=?
                    {where_clause}
                    """,
                    (new_retries, clean_err, now_ts + backoff, now_iso, *where_args),
                )
            if cur.rowcount == 0:
                return None
            updated = conn.execute("SELECT * FROM pipeline_outbox WHERE outbox_id=?", (outbox_id,)).fetchone()
            if updated is not None:
                if is_dead:
                    self._append_event(
                        conn,
                        event_type="pipeline.escalated",
                        source="scheduler",
                        task_id=updated["task_id"],
                        attempt_id=updated["attempt_id"],
                        payload_summary={
                            "code": "OUTBOX_DEAD_LETTER",
                            "stage": str(updated["event_type"]),
                            "reason": f"流水线事件 {updated['event_type']} 多次重试失败已进死信：{clean_err}"[:300],
                            "outbox_id": outbox_id,
                        },
                    )
                self._pending_notifications.append(
                    {
                        "kind": "outbox_retry",
                        "outbox_id": outbox_id,
                        "status": updated["status"],
                        "task_id": updated["task_id"],
                        "attempt_id": updated["attempt_id"],
                    }
                )
        return self._outbox_dict(updated) if updated is not None else None

    def list_pipeline_outbox(
        self,
        *,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id=?")
            params.append(task_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM pipeline_outbox {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._outbox_dict(r) for r in rows]

    def has_pending_outbox(self, task_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM pipeline_outbox WHERE task_id=? AND status IN ('PENDING', 'PROCESSING') LIMIT 1",
                (task_id,),
            ).fetchone()
        return row is not None

    def reserve_auto_rework(self, task_id: str, failed_attempt_id: str) -> tuple[bool, int, int]:
        """Idempotently reserve one auto-rework slot for a specific failed_attempt_id."""
        now_iso = self._now_iso()
        clean_failed = str(failed_attempt_id or "").strip()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT auto_rework_count, max_auto_reworks FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise EngineError(404, "NOT_FOUND", f"task not found: {task_id}")
            cur_count = int(row["auto_rework_count"] or 0)
            max_count = int(row["max_auto_reworks"] or 0)
            if clean_failed:
                already = conn.execute(
                    """
                    SELECT 1 FROM events
                    WHERE task_id=? AND attempt_id=? AND event_type='auto_rework.reserved'
                    LIMIT 1
                    """,
                    (task_id, clean_failed),
                ).fetchone()
                if already is not None:
                    return True, cur_count, max_count
            if cur_count >= max_count:
                return False, cur_count, max_count
            cur = conn.execute(
                """
                UPDATE tasks
                SET auto_rework_count = auto_rework_count + 1, updated_at = ?
                WHERE task_id = ? AND auto_rework_count < max_auto_reworks
                """,
                (now_iso, task_id),
            )
            if cur.rowcount == 0:
                refreshed = conn.execute(
                    "SELECT auto_rework_count, max_auto_reworks FROM tasks WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                return False, int(refreshed["auto_rework_count"]), int(refreshed["max_auto_reworks"])
            new_count = cur_count + 1
            self._append_event(
                conn,
                event_type="auto_rework.reserved",
                source="scheduler",
                task_id=task_id,
                attempt_id=clean_failed or None,
                payload_summary={"auto_rework_count": new_count, "max_auto_reworks": max_count},
            )
            return True, new_count, max_count

    def increment_auto_rework(self, task_id: str) -> tuple[bool, int, int]:
        """Backwards-compatible wrapper for atomic auto-rework reservation."""
        return self.reserve_auto_rework(task_id, "")

    # ---------------------------------------- P2: Single Active Leader Lease, Brief & Metrics

    DEFAULT_STANDBY_ORDER: tuple[str, ...] = (
        "gemini-neon",
        "gpt-6.2-sol",
        "deepseek-v4.1-flash-1017",
        "claude-sonnet-5.5",
    )

    _SECRET_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
        re.compile(r"(?is)<(?:think|thought|reasoning|chain_of_thought)>.*?</(?:think|thought|reasoning|chain_of_thought)>"),
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"),
        re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
        re.compile(r"\bmcp-[A-Za-z0-9_-]{8,}"),
        re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
    )

    @classmethod
    def _sanitize_public_brief_text(cls, raw: Any, max_len: int = 160) -> str:
        text = str(raw or "")
        for pat in cls._SECRET_REDACTION_PATTERNS:
            text = pat.sub("[REDACTED]", text)
        collapsed = " ".join(text.split())
        if len(collapsed) > max_len:
            return collapsed[: max(0, max_len - 1)] + "…"
        return collapsed

    def _ensure_leader_lease_row(self, conn: sqlite3.Connection) -> sqlite3.Row:
        now_iso = self._now_iso()
        conn.execute(
            """
            INSERT OR IGNORE INTO leader_lease(
                singleton_id, holder_binding_id, holder_model_id, holder_client_app,
                holder_session_id, epoch, heartbeat_at, expires_at,
                standby_order_json, handoff_note, updated_at
            ) VALUES (1, '', '', '', '', 0, 0, 0, ?, '', ?)
            """,
            (json.dumps(list(self.DEFAULT_STANDBY_ORDER), ensure_ascii=False), now_iso),
        )
        row = conn.execute("SELECT * FROM leader_lease WHERE singleton_id=1").fetchone()
        assert row is not None
        return row

    @classmethod
    def _lease_dict(cls, row: sqlite3.Row, now: float) -> dict[str, Any]:
        holder = str(row["holder_binding_id"] or "")
        expires_at = float(row["expires_at"] or 0.0)
        epoch = int(row["epoch"] or 0)
        active = bool(holder and expires_at > now)
        expired = bool(holder and expires_at <= now)
        try:
            standby = json.loads(row["standby_order_json"] or "[]")
            if not isinstance(standby, list):
                standby = []
        except ValueError:
            standby = []
        return {
            "epoch": epoch,
            "holder_binding_id": holder,
            "holder_model_id": str(row["holder_model_id"] or ""),
            "holder_client_app": str(row["holder_client_app"] or ""),
            "holder_session_id": str(row["holder_session_id"] or ""),
            "heartbeat_at": float(row["heartbeat_at"] or 0.0),
            "expires_at": expires_at,
            "active": active,
            "expired": expired,
            "ttl_remaining_seconds": max(0.0, round(expires_at - now, 1)) if active else 0.0,
            "standby_order": standby,
            "handoff_note": cls._sanitize_public_brief_text(row["handoff_note"] or "", max_len=240),
            "updated_at": str(row["updated_at"] or ""),
        }

    def _verify_leader_fencing_tx(
        self,
        conn: sqlite3.Connection,
        *,
        binding_id: str | None,
        claimed_epoch: int | None,
        now: float,
    ) -> int:
        """Enforce single active leader fencing atomically inside BEGIN IMMEDIATE transaction."""
        row = self._ensure_leader_lease_row(conn)
        cur_epoch = int(row["epoch"] or 0)
        cur_holder = str(row["holder_binding_id"] or "")
        cur_expires = float(row["expires_at"] or 0.0)
        active = bool(cur_holder and cur_expires > now)

        if claimed_epoch is not None and int(claimed_epoch) != cur_epoch:
            raise EngineError(
                409,
                "STALE_LEADER_EPOCH",
                f"领队任期已过期（请求 epoch={claimed_epoch}，当前 epoch={cur_epoch}），请先获取最新租约或交接简报",
            )
        # Backwards compatible when lease system has never been activated (epoch == 0).
        if cur_epoch == 0:
            return 0
        if claimed_epoch is None:
            raise EngineError(
                409,
                "STALE_LEADER_EPOCH",
                f"领队租约已启用（epoch={cur_epoch}），协调写操作必须显式携带当前 X-Leader-Epoch",
            )
        clean_bid = str(binding_id or "").strip()
        if not active:
            raise EngineError(
                409,
                "STALE_LEADER_EPOCH",
                f"当前无活跃值班领队租约（epoch={cur_epoch} 已过期或已释放），请先重新申领领队租约",
            )
        if not clean_bid or clean_bid != cur_holder:
            raise EngineError(
                409,
                "STALE_LEADER_EPOCH",
                f"指挥权已移交至另一值班领队（epoch={cur_epoch}），旧领队请求已拦截",
            )
        return cur_epoch

    def verify_leader_fencing(
        self,
        *,
        binding_id: str | None = None,
        claimed_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Validate a Leader MCP binding against the active leader_lease epoch."""
        with self._tx() as conn:
            now = self._now()
            self._verify_leader_fencing_tx(conn, binding_id=binding_id, claimed_epoch=claimed_epoch, now=now)
            row = conn.execute("SELECT * FROM leader_lease WHERE singleton_id=1").fetchone()
            assert row is not None
            return self._lease_dict(row, now)

    def record_team_proposal(
        self,
        *,
        task_id: str,
        binding_id: str,
        claimed_epoch: int | None,
        proposal_data: dict[str, Any],
    ) -> tuple[str, int]:
        """Atomically verify leader fencing and persist team.proposed with leader_epoch in ONE transaction."""
        with self._tx() as conn:
            now = self._now()
            cur_epoch = self._verify_leader_fencing_tx(
                conn, binding_id=binding_id, claimed_epoch=claimed_epoch, now=now
            )
            payload = dict(proposal_data, leader_epoch=cur_epoch)
            ev_id = self._append_event(
                conn,
                event_type="team.proposed",
                source="leader",
                task_id=task_id,
                payload_summary=payload,
            )
            return ev_id, cur_epoch

    def get_leader_lease(self) -> dict[str, Any]:
        with self._tx() as conn:
            now = self._now()
            row = self._ensure_leader_lease_row(conn)
            return self._lease_dict(row, now)

    def acquire_leader_lease(
        self,
        *,
        actor: str,
        holder_binding_id: str,
        holder_model_id: str = "",
        holder_client_app: str = "",
        holder_session_id: str = "",
        ttl_seconds: float = 120.0,
        force: bool = False,
        expected_epoch: int | None = None,
        handoff_note: str = "",
    ) -> dict[str, Any]:
        """Atomically acquire, renew, or Owner-preempt the singleton active leader lease."""
        if actor not in ("owner", "leader"):
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 或 Leader 可操作领队租约")
        if force and actor != "owner":
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可强制切换值班领队")
        clean_bid = _clean_text(holder_binding_id, "holder_binding_id", max_len=128)
        clean_model = _clean_text(holder_model_id, "holder_model_id", required=False, max_len=64)
        clean_client = _clean_text(holder_client_app, "holder_client_app", required=False, max_len=64)
        clean_sess = _clean_text(holder_session_id, "holder_session_id", required=False, max_len=128)
        clean_note = self._sanitize_public_brief_text(
            _clean_text(handoff_note, "handoff_note", required=False, max_len=600), max_len=240
        )
        ttl = float(ttl_seconds)
        if not (10.0 <= ttl <= 3600.0):
            raise EngineError(422, "INVALID_REQUEST", "ttl_seconds 必须在 10 到 3600 之间")

        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            row = self._ensure_leader_lease_row(conn)
            cur_epoch = int(row["epoch"] or 0)
            cur_holder = str(row["holder_binding_id"] or "")
            cur_expires = float(row["expires_at"] or 0.0)
            cur_active = bool(cur_holder and cur_expires > now)

            if force:
                new_epoch = cur_epoch + 1
                outcome = "TAKEN_OVER"
                ev_type = "leader.lease_taken_over"
            else:
                if expected_epoch is not None and int(expected_epoch) != cur_epoch:
                    raise EngineError(
                        409,
                        "STALE_LEADER_EPOCH",
                        f"expected_epoch={expected_epoch} 与当前 epoch={cur_epoch} 不一致",
                    )
                if cur_active and cur_holder != clean_bid:
                    raise EngineError(
                        409,
                        "LEADER_LEASE_HELD",
                        f"当前值班领队租约有效（holder={row['holder_model_id'] or cur_holder}, epoch={cur_epoch}），需等待过期或由 Owner 强制交棒",
                    )
                if cur_active and cur_holder == clean_bid:
                    new_epoch = cur_epoch
                    outcome = "RENEWED"
                    ev_type = "leader.lease_renewed"
                else:
                    new_epoch = cur_epoch + 1
                    outcome = "ACQUIRED"
                    ev_type = "leader.lease_acquired"

            next_note = clean_note if clean_note else self._sanitize_public_brief_text(row["handoff_note"] or "", max_len=240)
            conn.execute(
                """
                UPDATE leader_lease
                SET holder_binding_id=?, holder_model_id=?, holder_client_app=?,
                    holder_session_id=?, epoch=?, heartbeat_at=?, expires_at=?,
                    handoff_note=?, updated_at=?
                WHERE singleton_id=1
                """,
                (
                    clean_bid,
                    clean_model or str(row["holder_model_id"] or ""),
                    clean_client or str(row["holder_client_app"] or ""),
                    clean_sess,
                    new_epoch,
                    now,
                    now + ttl,
                    next_note,
                    now_iso,
                ),
            )
            if outcome != "RENEWED":
                self._append_event(
                    conn,
                    event_type=ev_type,
                    source=actor,
                    payload_summary={
                        "previous_holder": cur_holder,
                        "previous_epoch": cur_epoch,
                        "holder_binding_id": clean_bid,
                        "holder_model_id": clean_model,
                        "holder_client_app": clean_client,
                        "epoch": new_epoch,
                        "expires_at": now + ttl,
                        "handoff_note": clean_note,
                    },
                )
            updated = conn.execute("SELECT * FROM leader_lease WHERE singleton_id=1").fetchone()
            assert updated is not None
            return {"outcome": outcome, "lease": self._lease_dict(updated, now)}

    def heartbeat_leader_lease(
        self,
        *,
        holder_binding_id: str,
        epoch: int,
        ttl_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Renew active leader lease; rejects stale epoch or non-holder (clock sampled inside write lock)."""
        clean_bid = _clean_text(holder_binding_id, "holder_binding_id", max_len=128)
        ttl = float(ttl_seconds)
        if not (10.0 <= ttl <= 3600.0):
            raise EngineError(422, "INVALID_REQUEST", "ttl_seconds 必须在 10 到 3600 之间")
        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            row = self._ensure_leader_lease_row(conn)
            cur_epoch = int(row["epoch"] or 0)
            cur_holder = str(row["holder_binding_id"] or "")
            cur_expires = float(row["expires_at"] or 0.0)
            if cur_epoch != int(epoch) or cur_holder != clean_bid or cur_expires <= now:
                raise EngineError(
                    409,
                    "STALE_LEADER_EPOCH",
                    f"领队心跳续约被拒绝（请求 epoch={epoch}，当前 epoch={cur_epoch}，租约已失效或已易主）",
                )
            conn.execute(
                """
                UPDATE leader_lease
                SET heartbeat_at=?, expires_at=?, updated_at=?
                WHERE singleton_id=1 AND epoch=? AND holder_binding_id=?
                """,
                (now, now + ttl, now_iso, cur_epoch, clean_bid),
            )
            updated = conn.execute("SELECT * FROM leader_lease WHERE singleton_id=1").fetchone()
            assert updated is not None
            return {"outcome": "RENEWED", "lease": self._lease_dict(updated, now)}

    def release_leader_lease(
        self,
        *,
        actor: str,
        holder_binding_id: str = "",
        epoch: int | None = None,
        handoff_note: str = "",
    ) -> dict[str, Any]:
        """Vacate the active leader lease and advance epoch so stale holders cannot write."""
        if actor not in ("owner", "leader"):
            raise EngineError(403, "AUTH_FAILED", "无权释放领队租约")
        clean_note = self._sanitize_public_brief_text(
            _clean_text(handoff_note, "handoff_note", required=False, max_len=600), max_len=240
        )
        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            row = self._ensure_leader_lease_row(conn)
            cur_epoch = int(row["epoch"] or 0)
            cur_holder = str(row["holder_binding_id"] or "")
            if actor != "owner":
                if epoch is None or int(epoch) != cur_epoch:
                    raise EngineError(409, "STALE_LEADER_EPOCH", "领队主动释放必须携带当前匹配 epoch")
                if not holder_binding_id or holder_binding_id != cur_holder:
                    raise EngineError(409, "STALE_LEADER_EPOCH", "非当前值班领队，无法释放租约")
            new_epoch = cur_epoch + 1
            conn.execute(
                """
                UPDATE leader_lease
                SET holder_binding_id='', holder_model_id='', holder_client_app='',
                    holder_session_id='', epoch=?, expires_at=0, handoff_note=?, updated_at=?
                WHERE singleton_id=1
                """,
                (new_epoch, clean_note, now_iso),
            )
            self._append_event(
                conn,
                event_type="leader.lease_released",
                source=actor,
                payload_summary={
                    "previous_holder": cur_holder,
                    "previous_epoch": cur_epoch,
                    "epoch": new_epoch,
                    "handoff_note": clean_note,
                },
            )
            updated = conn.execute("SELECT * FROM leader_lease WHERE singleton_id=1").fetchone()
            assert updated is not None
            return {"outcome": "RELEASED", "lease": self._lease_dict(updated, now)}

    def set_leader_standby_order(self, *, actor: str, standby_order: list[str]) -> dict[str, Any]:
        """Persist Owner-configured leader succession order."""
        if actor != "owner":
            raise EngineError(403, "AUTH_FAILED", "仅 Owner 可设置领队候补顺位")
        if not isinstance(standby_order, list) or not standby_order or len(standby_order) > 10:
            raise EngineError(422, "INVALID_REQUEST", "standby_order 须为 1-10 个有效模型 ID")
        canonical: list[str] = []
        for raw_m in standby_order:
            prof = self.profiles.get(str(raw_m or ""))
            if prof is None:
                raise EngineError(422, "MODEL_UNKNOWN", f"候补队列包含未知模型：{raw_m}")
            if prof.model_id not in canonical:
                canonical.append(prof.model_id)
        with self._tx() as conn:
            now = self._now()
            now_iso = _iso_from_ts(now)
            self._ensure_leader_lease_row(conn)
            conn.execute(
                "UPDATE leader_lease SET standby_order_json=?, updated_at=? WHERE singleton_id=1",
                (json.dumps(canonical, ensure_ascii=False), now_iso),
            )
            self._append_event(
                conn,
                event_type="leader.standby_updated",
                source=actor,
                payload_summary={"standby_order": canonical},
            )
            updated = conn.execute("SELECT * FROM leader_lease WHERE singleton_id=1").fetchone()
            assert updated is not None
            return self._lease_dict(updated, now)

    def get_leader_brief(self, *, readings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Assemble a sanitized, strictly bounded (<1500 Token / <=4500 chars) battle snapshot from SQLite."""
        from ..subscriptions import pool_pacing

        now = self._now()
        with self._lock:
            lease_row = self._ensure_leader_lease_row(self._conn)
            lease = self._lease_dict(lease_row, now)
            total_open_tasks = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('MERGED', 'CLOSED')"
                ).fetchone()[0]
            )
            total_in_flight = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM attempts a JOIN tasks t ON t.active_attempt_id=a.attempt_id "
                    "WHERE t.status NOT IN ('MERGED', 'CLOSED') AND a.status != 'RECONCILING'"
                ).fetchone()[0]
            )
            total_reconciling = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM attempts a JOIN tasks t ON t.active_attempt_id=a.attempt_id "
                    "WHERE t.status NOT IN ('MERGED', 'CLOSED') AND a.status = 'RECONCILING'"
                ).fetchone()[0]
            )
            all_verified_rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status='VERIFIED' ORDER BY updated_at DESC"
            ).fetchall()
            task_rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status NOT IN ('MERGED', 'CLOSED') ORDER BY updated_at DESC LIMIT 12"
            ).fetchall()
            pending_outbox_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM pipeline_outbox WHERE status IN ('PENDING', 'PROCESSING')"
                ).fetchone()[0]
            )
            dead_letter_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM pipeline_outbox WHERE status='DEAD_LETTER'"
                ).fetchone()[0]
            )
            esc_rows = self._conn.execute(
                """
                SELECT task_id, attempt_id, payload_summary, created_at
                FROM events
                WHERE event_type='pipeline.escalated'
                ORDER BY seq DESC LIMIT 6
                """
            ).fetchall()
            dec_rows = self._conn.execute(
                """
                SELECT event_type, source, task_id, payload_summary, created_at
                FROM events
                WHERE event_type IN (
                    'task.created', 'qa.passed', 'qa.failed', 'merge.approved',
                    'leader.lease_acquired', 'leader.lease_taken_over', 'leader.lease_released'
                )
                ORDER BY seq DESC LIMIT 8
                """
            ).fetchall()
            pools_raw = self.list_pool_states()
            ready_for_merge: list[dict[str, Any]] = []
            total_ready_for_merge = 0
            for vrow in all_verified_rows:
                vt = self._task_dict(vrow)
                if self.review_constraints(vt).get("passed"):
                    total_ready_for_merge += 1
                    if len(ready_for_merge) < 8:
                        ready_for_merge.append(
                            {
                                "task_id": vt["task_id"],
                                "objective": self._sanitize_public_brief_text(vt["objective"], max_len=80),
                                "verified_commit_sha": vt.get("verified_commit_sha") or "",
                            }
                        )
            active_tasks: list[dict[str, Any]] = []
            for row in task_rows:
                t = self._task_dict(row)
                rev = self.review_constraints(t)
                active_att = None
                if t.get("active_attempt_id"):
                    arow = self._conn.execute(
                        "SELECT attempt_id, model_id, effort, status FROM attempts WHERE attempt_id=?",
                        (t["active_attempt_id"],),
                    ).fetchone()
                    if arow is not None:
                        active_att = {
                            "attempt_id": arow["attempt_id"],
                            "model_id": arow["model_id"],
                            "effort": arow["effort"],
                            "status": arow["status"],
                        }
                active_tasks.append(
                    {
                        "task_id": t["task_id"],
                        "objective": self._sanitize_public_brief_text(t["objective"], max_len=80),
                        "status": t["status"],
                        "lane": t.get("lane", "L1_STANDARD"),
                        "preapproved_reviewer": t.get("preapproved_reviewer_model", ""),
                        "reworks": f"{t.get('auto_rework_count', 0)}/{t.get('max_auto_reworks', 0)}",
                        "review_passed": bool(rev.get("passed")),
                        "review_rejected": bool(rev.get("rejected")),
                        "active_attempt": active_att,
                    }
                )

        escalations = []
        for er in esc_rows:
            ps = json.loads(er["payload_summary"] or "{}")
            escalations.append(
                {
                    "task_id": er["task_id"],
                    "code": self._sanitize_public_brief_text(ps.get("code", ""), max_len=48),
                    "stage": self._sanitize_public_brief_text(ps.get("stage", ""), max_len=32),
                    "reason": self._sanitize_public_brief_text(ps.get("reason") or "", max_len=100),
                    "at": er["created_at"],
                }
            )

        recent_decisions = []
        for dr in dec_rows:
            ps = json.loads(dr["payload_summary"] or "{}")
            recent_decisions.append(
                {
                    "event": dr["event_type"],
                    "source": dr["source"],
                    "task_id": dr["task_id"],
                    "note": self._sanitize_public_brief_text(
                        ps.get("objective")
                        or ps.get("handoff_note")
                        or ps.get("reason")
                        or ps.get("holder_model_id")
                        or "",
                        max_len=80,
                    ),
                    "at": dr["created_at"],
                }
            )

        pools_brief = []
        for p in pools_raw:
            pid = p["pool_id"]
            p_key = "antigravity_claude_gpt" if pid == "claude" else pid
            pacing = pool_pacing(p_key, readings[p_key]) if isinstance(readings, dict) and p_key in readings else None
            pools_brief.append(
                {
                    "pool_id": pid,
                    "availability": p["effective_availability"],
                    "slots": f"{p['in_use_slots']}/{p['effective_max_slots']}",
                    "pacing_tag": pacing["pacing_tag"] if pacing else None,
                    "remaining_pct": pacing["remaining_pct"] if pacing else None,
                    "balance_cny": pacing["balance_cny"] if pacing else None,
                }
            )

        public_lease = {
            "epoch": lease["epoch"],
            "active": lease["active"],
            "expired": lease["expired"],
            "holder_model_id": lease["holder_model_id"],
            "holder_client_app": lease["holder_client_app"],
            "expires_at": lease["expires_at"],
            "standby_order": list(lease["standby_order"])[:6],
            "handoff_note": self._sanitize_public_brief_text(lease["handoff_note"], max_len=160),
        }
        brief = {
            "generated_at": _iso_from_ts(now),
            "degraded_scheduler_only": bool(lease["epoch"] > 0 and not lease["active"]),
            "lease": public_lease,
            "summary": {
                "open_or_active_tasks": total_open_tasks,
                "ready_for_merge": total_ready_for_merge,
                "in_flight_attempts": total_in_flight,
                "reconciling_attempts": total_reconciling,
                "pending_outbox": pending_outbox_count,
                "dead_letter_outbox": dead_letter_count,
            },
            "ready_for_merge": ready_for_merge,
            "active_tasks": active_tasks,
            "escalations": escalations,
            "recent_decisions": recent_decisions,
            "pools": pools_brief[:8],
        }
        # Enforce hard <1500 token (~4500 char) budget even under heavy task/pool volume
        max_chars = 4500
        while len(json.dumps(brief, ensure_ascii=False)) > max_chars:
            if brief["recent_decisions"]:
                brief["recent_decisions"].pop()
            elif brief["escalations"]:
                brief["escalations"].pop()
            elif brief["active_tasks"]:
                brief["active_tasks"].pop()
            elif brief["ready_for_merge"]:
                brief["ready_for_merge"].pop()
            elif brief["pools"]:
                brief["pools"].pop()
            elif brief["lease"]["handoff_note"]:
                brief["lease"]["handoff_note"] = ""
            elif brief["lease"]["standby_order"]:
                brief["lease"]["standby_order"].pop()
            else:
                break
        return brief

    def get_model_metrics(self, *, limit_attempts: int = 500) -> dict[str, Any]:
        """Compute accurate post-task metrics over the MOST RECENT N attempts per model and (model, effort)."""
        safe_limit = max(1, min(int(limit_attempts), 2000))
        with self._lock:
            # Fetch MOST RECENT N attempts with deterministic tie-breaker (created_at DESC, rowid DESC),
            # then reverse to chronological order for task sequence analysis!
            att_rows = list(
                reversed(
                    self._conn.execute(
                        """
                        SELECT rowid AS _rowid, attempt_id, task_id, model_id, effort, status, failure_reason,
                               commit_sha, created_at, updated_at
                        FROM attempts
                        ORDER BY created_at DESC, rowid DESC
                        LIMIT ?
                        """,
                        (safe_limit,),
                    ).fetchall()
                )
            )
            qa_ids = {
                str(r[0])
                for r in self._conn.execute(
                    "SELECT DISTINCT attempt_id FROM events WHERE event_type='qa.dispatched' AND attempt_id IS NOT NULL"
                ).fetchall()
            }
            structured_report_ids = {
                str(r[0])
                for r in self._conn.execute(
                    "SELECT DISTINCT attempt_id FROM events "
                    "WHERE event_type IN ('client.submitted', 'client.failed') AND attempt_id IS NOT NULL"
                ).fetchall()
            }
            # Identify (task_id, model_id) pairs that already had an earlier non-QA dev attempt BEFORE this window
            # so a rework attempt at the window boundary is NEVER miscounted as a first-pass attempt!
            prior_dev_keys: set[tuple[str, str]] = set()
            if att_rows:
                min_ts = str(att_rows[0]["created_at"] or "")
                min_rid = int(att_rows[0]["_rowid"])
                window_task_ids = sorted({str(r["task_id"]) for r in att_rows})
                marks = ",".join("?" for _ in window_task_ids)
                for pr in self._conn.execute(
                    f"""
                    SELECT attempt_id, task_id, model_id, status, failure_reason
                    FROM attempts
                    WHERE task_id IN ({marks})
                      AND (created_at < ? OR (created_at = ? AND rowid < ?))
                    """,
                    (*window_task_ids, min_ts, min_ts, min_rid),
                ).fetchall():
                    paid = str(pr["attempt_id"])
                    if paid in qa_ids:
                        continue
                    if str(pr["status"] or "") == "CANCELLED" and str(pr["failure_reason"] or "") == "readonly_completed_slot_released":
                        continue
                    prior_dev_keys.add((str(pr["task_id"]), str(pr["model_id"] or "unknown")))

        def _parse_ts(raw: str | None) -> float | None:
            if not raw:
                return None
            try:
                return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None

        def _bucket() -> dict[str, Any]:
            return {
                "total_attempts": 0,
                "dev_attempts": 0,
                "qa_attempts": 0,
                "verified_count": 0,
                "failed_count": 0,
                "reconciling_count": 0,
                "cancelled_count": 0,
                "first_dev_tasks": 0,
                "first_pass_tasks": 0,
                "reworked_tasks": 0,
                "silent_failures": 0,
                "duration_sum": 0.0,
                "duration_samples": 0,
            }

        by_model: dict[str, dict[str, Any]] = {}
        by_model_effort: dict[tuple[str, str], dict[str, Any]] = {}
        # Map (task_id, model_id) -> (attempt_count, initial_effort, counted_rework)
        dev_seq: dict[tuple[str, str], dict[str, Any]] = {}

        for row in att_rows:
            aid = str(row["attempt_id"])
            tid = str(row["task_id"])
            mid = str(row["model_id"] or "unknown")
            eff = str(row["effort"] or "unknown")
            st = str(row["status"] or "")
            is_qa = aid in qa_ids
            is_readonly_cancel = st == "CANCELLED" and str(row["failure_reason"] or "") == "readonly_completed_slot_released"

            mb = by_model.setdefault(mid, _bucket())
            eb = by_model_effort.setdefault((mid, eff), _bucket())

            dur = None
            t0, t1 = _parse_ts(row["created_at"]), _parse_ts(row["updated_at"])
            if t0 is not None and t1 is not None and t1 >= t0 and st in ("VERIFIED", "FAILED", "CANCELLED"):
                dur = t1 - t0

            for b in (mb, eb):
                b["total_attempts"] += 1
                if is_qa:
                    b["qa_attempts"] += 1
                else:
                    b["dev_attempts"] += 1
                if st == "VERIFIED":
                    b["verified_count"] += 1
                elif st == "FAILED":
                    b["failed_count"] += 1
                elif st == "RECONCILING":
                    b["reconciling_count"] += 1
                elif st == "CANCELLED":
                    b["cancelled_count"] += 1
                if dur is not None:
                    b["duration_sum"] += dur
                    b["duration_samples"] += 1

            if not is_qa and not is_readonly_cancel:
                # Silent failure: terminal FAILED without ANY structured client report (client.submitted / client.failed)
                if st == "FAILED" and aid not in structured_report_ids:
                    mb["silent_failures"] += 1
                    eb["silent_failures"] += 1

                key = (tid, mid)
                if key in prior_dev_keys:
                    # Initial attempt fell outside the recent window; never miscount this rework as first_dev_tasks!
                    continue
                if key not in dev_seq:
                    if st in ("VERIFIED", "FAILED", "RECONCILING"):
                        dev_seq[key] = {"initial_effort": eff, "reworked": False}
                        mb["first_dev_tasks"] += 1
                        eb["first_dev_tasks"] += 1
                        if st == "VERIFIED":
                            mb["first_pass_tasks"] += 1
                            eb["first_pass_tasks"] += 1
                elif not dev_seq[key]["reworked"]:
                    # Attribute rework to the INITIAL (model, effort) that required rework so 0 <= rework_rate <= 1
                    dev_seq[key]["reworked"] = True
                    init_eff = dev_seq[key]["initial_effort"]
                    mb["reworked_tasks"] += 1
                    by_model_effort.setdefault((mid, init_eff), _bucket())["reworked_tasks"] += 1

        def _finalize(b: dict[str, Any]) -> dict[str, Any]:
            first_dev = b["first_dev_tasks"]
            dev_n = b["dev_attempts"]
            return {
                "total_attempts": b["total_attempts"],
                "dev_attempts": dev_n,
                "qa_attempts": b["qa_attempts"],
                "verified_count": b["verified_count"],
                "failed_count": b["failed_count"],
                "reconciling_count": b["reconciling_count"],
                "cancelled_count": b["cancelled_count"],
                "first_pass_rate": round(b["first_pass_tasks"] / first_dev, 4) if first_dev > 0 else None,
                "rework_rate": round(b["reworked_tasks"] / first_dev, 4) if first_dev > 0 else None,
                "silent_failure_rate": round(b["silent_failures"] / dev_n, 4) if dev_n > 0 else None,
                "avg_duration_seconds": (
                    round(b["duration_sum"] / b["duration_samples"], 2) if b["duration_samples"] > 0 else None
                ),
            }

        return {
            "window": "most_recent",
            "sample_attempts": len(att_rows),
            "by_model": {mid: _finalize(b) for mid, b in sorted(by_model.items())},
            "by_model_effort": [
                {"model_id": mid, "effort": eff, **_finalize(b)}
                for (mid, eff), b in sorted(by_model_effort.items())
            ],
        }
