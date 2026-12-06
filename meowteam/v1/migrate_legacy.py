"""Idempotent read-only-source migrator from legacy meowteam.sqlite3 into V1 single DB."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote
from uuid import uuid5, NAMESPACE_URL

from .engine import V1ControlEngine


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _connect_readonly(path: Path) -> sqlite3.Connection:
    resolved = path.resolve()
    uri = f"file:{quote(resolved.as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def migrate_legacy_sqlite(
    legacy_db_path: Path | str,
    target_engine: V1ControlEngine,
    *,
    legacy_source_label: str = "legacy_meowteam",
) -> dict[str, Any]:
    """Migrate tasks and immutable events from a legacy meowteam.sqlite3 (read-only) into V1.

    Guarantees:
    - Never writes to `legacy_db_path`.
    - Preserves original `task_id` and append-only historical events.
    - Migrates legacy `queued` and `pending_owner` tasks to `OPEN` with `dispatch_frozen=1`
      so the scheduler NEVER claims or auto-dispatches them until Owner closes or unfreezes.
    - Fully idempotent: repeating migration produces zero duplicate tasks or events.
    """
    source = Path(legacy_db_path)
    if not source.is_file():
        raise FileNotFoundError(f"Legacy database not found: {source}")

    migrated_tasks = 0
    skipped_tasks = 0
    migrated_events = 0
    skipped_events = 0
    frozen_task_ids: list[str] = []

    with closing(_connect_readonly(source)) as src_conn:
        task_rows = src_conn.execute("SELECT id, status, assignee, created, data FROM tasks ORDER BY rowid ASC").fetchall()
        event_rows = src_conn.execute("SELECT seq, task_id, envelope FROM events ORDER BY seq ASC").fetchall()

    now_iso = _utc_now_iso()
    with target_engine._tx() as dst:
        for row in task_rows:
            tid = str(row["id"])
            old_status = str(row["status"])
            payload = json.loads(row["data"])
            exists = dst.execute("SELECT 1 FROM tasks WHERE task_id=?", (tid,)).fetchone()
            if exists is not None:
                skipped_tasks += 1
                continue

            objective = str(payload.get("objective") or f"Legacy task {tid}")
            context = str(payload.get("context") or "")
            criteria = payload.get("acceptance_criteria") or []
            created_at = str(payload.get("created_at") or row["created"] or now_iso)
            updated_at = str(payload.get("updated_at") or created_at)
            attempts = int(payload.get("attempts") or 0)

            # Map legacy statuses strictly per S0 disposition policy.
            if old_status in ("queued", "pending_owner", "running", "waiting_leader"):
                v1_status = "OPEN"
                dispatch_frozen = 1
                if old_status == "queued":
                    freeze_reason = (
                        f"migrated legacy queued task (attempts={attempts}); "
                        "dispatch frozen pending Owner close or re-authorization"
                    )
                elif old_status == "pending_owner":
                    freeze_reason = (
                        "migrated legacy pending_owner task (no verified candidate commit SHA); "
                        "dispatch frozen pending Owner disposition"
                    )
                else:
                    freeze_reason = f"migrated legacy {old_status} task; dispatch frozen for reconciliation"
                close_reason = None
                frozen_task_ids.append(tid)
            else:
                # Historical review / accepted / merge_authorized / failed / rejected / merge_denied
                # preserved read-only as CLOSED with legacy_status retained (never auto-dispatched).
                v1_status = "CLOSED"
                dispatch_frozen = 1
                freeze_reason = f"archived legacy task (status={old_status})"
                close_reason = f"migrated_legacy_archived:{old_status}"

            dst.execute(
                """
                INSERT INTO tasks(
                    task_id, objective, context, acceptance_criteria_json,
                    repo_ref, base_sha, verify_cmd_id, status,
                    active_attempt_id, dispatch_frozen, freeze_reason,
                    close_reason, legacy_status, legacy_source,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, '', '', '', ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    objective,
                    context,
                    json.dumps(criteria, ensure_ascii=False),
                    v1_status,
                    dispatch_frozen,
                    freeze_reason,
                    close_reason,
                    old_status,
                    legacy_source_label,
                    created_at,
                    updated_at,
                ),
            )
            migration_event_id = uuid5(NAMESPACE_URL, f"meowai-v1-migrate:{legacy_source_label}:task:{tid}").hex
            dst.execute(
                """
                INSERT OR IGNORE INTO events(
                    event_id, task_id, event_type, source, created_at, payload_summary
                ) VALUES (?, ?, 'legacy.task_migrated', 'migrator', ?, ?)
                """,
                (
                    migration_event_id,
                    tid,
                    now_iso,
                    json.dumps(
                        {
                            "legacy_status": old_status,
                            "legacy_assignee": str(row["assignee"]),
                            "legacy_attempts": attempts,
                            "v1_status": v1_status,
                            "dispatch_frozen": bool(dispatch_frozen),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ),
            )
            migrated_tasks += 1

        for erow in event_rows:
            seq = int(erow["seq"])
            tid = str(erow["task_id"])
            env = json.loads(erow["envelope"])
            ev_id = uuid5(NAMESPACE_URL, f"meowai-v1-migrate:{legacy_source_label}:event:{seq}").hex
            if dst.execute("SELECT 1 FROM events WHERE event_id=?", (ev_id,)).fetchone() is not None:
                skipped_events += 1
                continue
            has_task = dst.execute("SELECT 1 FROM tasks WHERE task_id=?", (tid,)).fetchone() is not None
            dst.execute(
                """
                INSERT INTO events(
                    event_id, task_id, event_type, source, created_at, payload_summary
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    ev_id,
                    tid if has_task else None,
                    f"legacy.{env.get('type', 'event')}",
                    str(env.get("sender") or "legacy"),
                    str(env.get("timestamp") or now_iso),
                    json.dumps(
                        {
                            "legacy_seq": seq,
                            "recipient": env.get("recipient"),
                            "status": env.get("status"),
                            "payload": env.get("payload"),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                ),
            )
            migrated_events += 1

    return {
        "migrated_tasks": migrated_tasks,
        "skipped_tasks": skipped_tasks,
        "migrated_events": migrated_events,
        "skipped_events": skipped_events,
        "frozen_open_task_ids": frozen_task_ids,
    }
