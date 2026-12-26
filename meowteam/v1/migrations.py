"""Versioned SQLite schema migrations for the MeowAI V1 single-DB control engine."""
from __future__ import annotations

from datetime import datetime, timezone
import sqlite3

_MIGRATION_V1_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    repo_ref TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    verify_cmd_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'VERIFIED', 'MERGED', 'CLOSED')),
    active_attempt_id TEXT,
    dispatch_frozen INTEGER NOT NULL DEFAULT 0 CHECK (dispatch_frozen IN (0, 1)),
    freeze_reason TEXT,
    verified_attempt_id TEXT,
    verified_commit_sha TEXT,
    verified_evidence_ref TEXT,
    merged_sha TEXT,
    close_reason TEXT,
    legacy_status TEXT,
    legacy_source TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at, task_id);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    adapter_id TEXT NOT NULL,
    provider_account_ref TEXT NOT NULL DEFAULT '',
    external_session_ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('BINDING', 'ACTIVE', 'LOST', 'CLOSED')),
    trust_level TEXT NOT NULL CHECK (trust_level IN ('L1', 'L2', 'L3')),
    requested_model TEXT NOT NULL DEFAULT '',
    requested_effort TEXT NOT NULL DEFAULT '',
    verified_model TEXT,
    verified_effort TEXT,
    verification_basis TEXT NOT NULL DEFAULT '',
    session_token_hash TEXT,
    token_expires_at REAL,
    last_heartbeat_at REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_adapter_status ON sessions(adapter_id, status);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT REFERENCES sessions(session_id),
    dispatch_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    pool_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    effort TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'QUEUED', 'DISPATCHING', 'RUNNING', 'RECONCILING',
            'SUBMITTED', 'VERIFIED', 'FAILED', 'CANCELLED'
        )
    ),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    workspace_path TEXT,
    lease_expires_at REAL,
    infra_heartbeat_at REAL,
    task_progress_at REAL,
    commit_sha TEXT,
    evidence_ref TEXT,
    override_id TEXT,
    failure_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_attempts_pool_status ON attempts(pool_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_attempt_per_task
    ON attempts(task_id)
    WHERE status IN ('QUEUED', 'DISPATCHING', 'RUNNING', 'RECONCILING', 'SUBMITTED');

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    task_id TEXT REFERENCES tasks(task_id),
    attempt_id TEXT REFERENCES attempts(attempt_id),
    session_id TEXT REFERENCES sessions(session_id),
    dispatch_id TEXT,
    report_id TEXT,
    payload_hash TEXT,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_summary TEXT NOT NULL,
    evidence_ref TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_task_seq ON events(task_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_unique_report
    ON events(task_id, attempt_id, dispatch_id, report_id)
    WHERE report_id IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS trg_v1_events_no_update
    BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events table is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_v1_events_no_delete
    BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events table is append-only'); END;

CREATE TABLE IF NOT EXISTS pool_states (
    pool_id TEXT PRIMARY KEY,
    availability TEXT NOT NULL CHECK (
        availability IN ('AVAILABLE', 'LOW', 'COOLDOWN', 'EXHAUSTED', 'UNKNOWN')
    ),
    max_slots INTEGER NOT NULL CHECK (max_slots >= 0),
    checked_at TEXT,
    expires_at REAL,
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_overrides (
    override_id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    account_ref TEXT NOT NULL,
    pool_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    target_attempt_id TEXT,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    consumed_attempt_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_overrides_task_pool ON audit_overrides(task_id, pool_id);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    commit_sha TEXT NOT NULL,
    evidence_ref TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('MERGE', 'CLOSE')),
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    merged_sha TEXT,
    created_at TEXT NOT NULL
);
"""

_MIGRATION_V2_SQL = """
CREATE TABLE IF NOT EXISTS cockpit_presence (
    model_id TEXT PRIMARY KEY,
    client_app TEXT NOT NULL,
    channel_type TEXT NOT NULL DEFAULT 'mcp',
    live_status TEXT NOT NULL DEFAULT 'IDLE',
    activity TEXT NOT NULL DEFAULT '',
    active_conversation_id TEXT NOT NULL DEFAULT '',
    observed_model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    last_seen_at REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cockpit_selected_sessions (
    conversation_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    client_app TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    selected_by TEXT NOT NULL DEFAULT 'owner',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cockpit_selected_model
    ON cockpit_selected_sessions(model_id, created_at);

CREATE TABLE IF NOT EXISTS cockpit_mcp_bindings (
    binding_id TEXT PRIMARY KEY,
    client_app TEXT NOT NULL,
    model_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REVOKED')),
    created_at TEXT NOT NULL,
    expires_at REAL
);
CREATE INDEX IF NOT EXISTS idx_cockpit_mcp_scope
    ON cockpit_mcp_bindings(client_app, model_id, session_id, status);

CREATE TABLE IF NOT EXISTS cockpit_messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    model_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool', 'system')),
    sender TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    delivery_status TEXT NOT NULL DEFAULT 'QUEUED' CHECK (
        delivery_status IN ('QUEUED', 'LEASED', 'SENT', 'DELIVERED', 'MIRRORED', 'FAILED')
    ),
    lease_id TEXT,
    leased_by_session TEXT,
    lease_expires_at REAL,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    acked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cockpit_messages_model_seq
    ON cockpit_messages(model_id, conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_cockpit_messages_inbox
    ON cockpit_messages(model_id, session_id, role, delivery_status, seq);
"""

_MIGRATION_V3_SQL = """
ALTER TABLE cockpit_selected_sessions
    ADD COLUMN show_progress_summary INTEGER NOT NULL DEFAULT 0 CHECK (show_progress_summary IN (0, 1));
ALTER TABLE cockpit_messages
    ADD COLUMN progress_summary TEXT NOT NULL DEFAULT '';
"""

_MIGRATION_V4_SQL = """
CREATE TABLE IF NOT EXISTS cockpit_reader_cursors (
    session_key TEXT PRIMARY KEY,
    client_app TEXT NOT NULL,
    session_ref TEXT NOT NULL,
    file_path TEXT NOT NULL DEFAULT '',
    file_ino TEXT NOT NULL DEFAULT '',
    prefix_len INTEGER NOT NULL DEFAULT 0,
    prefix_sha256 TEXT NOT NULL DEFAULT '',
    byte_offset INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cockpit_reader_cursors_app
    ON cockpit_reader_cursors(client_app, session_ref);
"""

_MIGRATION_V5_SQL = """
ALTER TABLE cockpit_messages
    ADD COLUMN source_client_app TEXT NOT NULL DEFAULT '';
ALTER TABLE cockpit_messages
    ADD COLUMN source_model_id TEXT NOT NULL DEFAULT '';
ALTER TABLE cockpit_messages
    ADD COLUMN source_conversation_id TEXT NOT NULL DEFAULT '';
ALTER TABLE cockpit_messages
    ADD COLUMN source_verified INTEGER NOT NULL DEFAULT 0 CHECK (source_verified IN (0, 1));
ALTER TABLE cockpit_messages
    ADD COLUMN reply_to_message_id TEXT NOT NULL DEFAULT '';
ALTER TABLE cockpit_messages
    ADD COLUMN target_model_id TEXT NOT NULL DEFAULT '';
ALTER TABLE cockpit_messages
    ADD COLUMN target_conversation_id TEXT NOT NULL DEFAULT '';
"""

_MIGRATION_V6_SQL = """
ALTER TABLE attempts
    ADD COLUMN client_entrypoint TEXT NOT NULL DEFAULT '';
ALTER TABLE attempts
    ADD COLUMN observed_model TEXT NOT NULL DEFAULT 'UNKNOWN';
ALTER TABLE attempts
    ADD COLUMN observed_effort TEXT NOT NULL DEFAULT 'UNKNOWN';
ALTER TABLE attempts
    ADD COLUMN observed_provider TEXT NOT NULL DEFAULT '';
ALTER TABLE attempts
    ADD COLUMN param_verification_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (
        param_verification_status IN ('UNKNOWN', 'MATCHED', 'DEVIATED', 'MISMATCH')
    );
ALTER TABLE attempts
    ADD COLUMN param_evidence_ref TEXT NOT NULL DEFAULT '';
ALTER TABLE attempts
    ADD COLUMN handoff_id TEXT;

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    from_attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    from_session_id TEXT REFERENCES sessions(session_id),
    from_external_session_ref TEXT NOT NULL DEFAULT '',
    to_attempt_id TEXT REFERENCES attempts(attempt_id),
    to_session_id TEXT REFERENCES sessions(session_id),
    to_external_session_ref TEXT NOT NULL DEFAULT '',
    trigger_reason TEXT NOT NULL CHECK (
        trigger_reason IN (
            'PHASE_COMPLETED',
            'CONTEXT_LIMIT',
            'CONSECUTIVE_FAILURES',
            'REPO_EVIDENCE_CONFLICT',
            'MODEL_OR_EFFORT_SWITCH'
        )
    ),
    status TEXT NOT NULL CHECK (
        status IN (
            'PENDING_RECONCILE',
            'READY',
            'RESUMED',
            'CANCELLED'
        )
    ),
    requested_model TEXT NOT NULL DEFAULT '',
    requested_effort TEXT NOT NULL DEFAULT '',
    requested_client_entrypoint TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    candidate_commit_sha TEXT NOT NULL DEFAULT '',
    packet_json TEXT NOT NULL,
    packet_sha256 TEXT NOT NULL,
    repo_confirmed_sha TEXT NOT NULL DEFAULT '',
    repo_confirmed_at TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_handoffs_task ON handoffs(task_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_handoff_per_task
    ON handoffs(task_id)
    WHERE status IN ('PENDING_RECONCILE', 'READY');

CREATE TABLE IF NOT EXISTS runner_stop_credentials (
    credential_id TEXT PRIMARY KEY,
    adapter_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    dispatch_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at REAL NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runner_stop_creds_attempt
    ON runner_stop_credentials(attempt_id, dispatch_id);
"""

_MIGRATION_V7_SQL = """
ALTER TABLE cockpit_messages
    ADD COLUMN target_message_id TEXT REFERENCES cockpit_messages(message_id);
"""

_MIGRATION_V8_SQL = """
ALTER TABLE tasks ADD COLUMN lane TEXT NOT NULL DEFAULT 'L1_STANDARD';
ALTER TABLE tasks ADD COLUMN preapproved_reviewer_model TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN preapproved_reviewer_effort TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN max_auto_reworks INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN auto_rework_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN in_scope_paths_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN out_of_scope_paths_json TEXT NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS pipeline_outbox (
    outbox_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt_id TEXT REFERENCES attempts(attempt_id),
    event_type TEXT NOT NULL CHECK (
        event_type IN (
            'ATTEMPT_SUBMITTED',
            'VERIFY_PASSED',
            'VERIFY_FAILED',
            'QA_PASSED',
            'QA_FAILED',
            'PIPELINE_ESCALATED'
        )
    ),
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'DONE', 'DEAD_LETTER')),
    claim_version INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    available_at REAL NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pipeline_outbox_status_avail
    ON pipeline_outbox(status, available_at, created_at);
CREATE INDEX IF NOT EXISTS idx_pipeline_outbox_task
    ON pipeline_outbox(task_id, created_at);
"""

_MIGRATION_V9_SQL = """
CREATE TABLE IF NOT EXISTS leader_lease (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    holder_binding_id TEXT NOT NULL DEFAULT '',
    holder_model_id TEXT NOT NULL DEFAULT '',
    holder_client_app TEXT NOT NULL DEFAULT '',
    holder_session_id TEXT NOT NULL DEFAULT '',
    epoch INTEGER NOT NULL DEFAULT 0,
    heartbeat_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    standby_order_json TEXT NOT NULL DEFAULT '["gemini-neon","gpt-6.2-sol","deepseek-v4.1-flash-1017","claude-sonnet-5.5"]',
    handoff_note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""

_MIGRATION_V10_SQL = """
ALTER TABLE tasks ADD COLUMN task_kind TEXT NOT NULL DEFAULT '';
CREATE TABLE task_registrations (
    key_hash TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_board ON tasks(created_at DESC, task_id DESC);
"""

_MIGRATION_V11_SQL = """
ALTER TABLE sessions ADD COLUMN mcp_binding_id TEXT REFERENCES cockpit_mcp_bindings(binding_id);
ALTER TABLE sessions ADD COLUMN mcp_member_id TEXT;
CREATE INDEX IF NOT EXISTS idx_sessions_mcp ON sessions(mcp_binding_id, status);
CREATE INDEX IF NOT EXISTS idx_attempts_session ON attempts(session_id, status);
"""

MIGRATIONS: tuple[tuple[int, str, str], ...] = (
    (1, "v1_core_four_tables_and_gate", _MIGRATION_V1_SQL),
    (2, "p2_live_model_cockpit_tables", _MIGRATION_V2_SQL),
    (3, "p2_progress_summary_columns", _MIGRATION_V3_SQL),
    (4, "p2_reader_cursors_table", _MIGRATION_V4_SQL),
    (5, "p2_reply_to_source_columns", _MIGRATION_V5_SQL),
    (6, "v1_client_handoff_and_param_audit", _MIGRATION_V6_SQL),
    (7, "v1_cockpit_reply_delivery_link", _MIGRATION_V7_SQL),
    (8, "v1_1_pipeline_outbox_and_preapproval", _MIGRATION_V8_SQL),
    (9, "v1_1_p2_leader_lease", _MIGRATION_V9_SQL),
    (10, "durable_task_registration", _MIGRATION_V10_SQL),
    (11, "scoped_mcp_sessions", _MIGRATION_V11_SQL),
)


CURRENT_SCHEMA_VERSION = MIGRATIONS[-1][0]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Apply all pending versioned migrations inside explicit transactions. Returns current version."""
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {
        int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    if applied and max(applied) > CURRENT_SCHEMA_VERSION:
        raise RuntimeError(f"Database schema {max(applied)} is newer than supported {CURRENT_SCHEMA_VERSION}")
    for version, name, sql in MIGRATIONS:
        if version in applied:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            # A concurrent bridge or Hub may have finished this migration while
            # we were waiting for its write lock (ALTER TABLE is not repeatable).
            if conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone():
                conn.commit()
                continue
            for statement in _split_sql_statements(sql):
                conn.execute(statement)
            now_iso = _utc_now_iso()
            # Seed Stage-1 default pool states (fail-closed UNKNOWN until observed; single slot for gemini).
            conn.execute(
                "INSERT OR IGNORE INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at) "
                "VALUES ('gemini', 'UNKNOWN', 1, NULL, NULL, 'default', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at) "
                "VALUES ('work_codex', 'UNKNOWN', 0, NULL, NULL, 'default', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at) "
                "VALUES ('deepseek', 'UNKNOWN', 0, NULL, NULL, 'default', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO pool_states(pool_id, availability, max_slots, checked_at, expires_at, source, updated_at) "
                "VALUES ('claude', 'EXHAUSTED', 0, NULL, NULL, 'paused_policy', ?)",
                (now_iso,),
            )
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, now_iso),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0]) if row else 0


def _split_sql_statements(sql: str) -> list[str]:
    """Split DDL containing BEGIN ... END trigger blocks safely."""
    statements: list[str] = []
    buf: list[str] = []
    in_trigger = False
    for raw_line in sql.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(raw_line)
        upper = stripped.upper()
        if upper.startswith("CREATE TRIGGER"):
            in_trigger = True
        if in_trigger:
            if upper.endswith("END;"):
                statements.append("\n".join(buf))
                buf = []
                in_trigger = False
        elif stripped.endswith(";"):
            statements.append("\n".join(buf))
            buf = []
    if buf:
        statements.append("\n".join(buf))
    return statements
