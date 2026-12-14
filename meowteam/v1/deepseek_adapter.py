"""Thin DeepSeek Harness client adapter over the shared V1 handoff & quota-gate contract.

Guarantees:
1. Strict cash-pool / quota gate enforcement: checks `BudgetGate.preflight` and/or
   `V1ControlEngine` pool state before EVERY launch or model/effort switch; NEVER bypasses
   an UNKNOWN/UNVERIFIED/STALE/EXHAUSTED cash-pool gate.
2. Persistent SQLite at-most-once launch guard + crash/restart reconciliation keyed by
   `(task_id, attempt_id)` so restarting after mid-claim or mid-execution interruption
   reconciles against the original attempt and NEVER double-executes the same task.
3. Explicit entrypoint separation:
   - `deepseek_harness_headless`: supports new session, resume (`--session-id`), model +
     effort override via temporary `--patch <overlay.yml>` (`agent-default-model`).
   - `deepseek_harness_webhook`: new session + model only (NO resume, NO per-request effort;
     explicit effort or resume is hard-rejected without silent drop or entrypoint switch!).
4. Real parameter evidence extraction from `session.v4.jsonl.zstd` `model/selection`
   (ZERO raw `reasoning`/`thinking` read or stored; unverifiable fields become `UNKNOWN`).
"""
from __future__ import annotations

from contextlib import closing, suppress
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
from typing import Any, NamedTuple

from ..budget import BudgetGate
from ..deepseek_limits import LaunchScope
from .client_capabilities import validate_client_entrypoint
from .cockpit import _decompress_complete_zstd_frames, default_deepseek_sessions_dir
from .engine import EngineError, V1ControlEngine
from .profiles import DSH_EXECUTION_PROVIDER
from .handoff import evaluate_param_verification

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{3,128}$")
_LAUNCHABLE_ATTEMPT_STATUSES = ("QUEUED", "DISPATCHING")

DSH_MODEL_MAP: dict[str, tuple[str, str]] = {
    # Canonical V1 model_id -> (dsh provider, dsh model slug)
    "deepseek-v4.1-flash-1017": (DSH_EXECUTION_PROVIDER, "deepseek-flash"),
    "deepseek-v4.1-flash-1214": (DSH_EXECUTION_PROVIDER, "deepseek-flash"),
}


class _LaunchBinding(NamedTuple):
    workspace: str
    device: int
    inode: int
    session_digest: str
    provider: str
    model: str


class RunnerNotStarted(Exception):
    """Runner guarantees no process was spawned and no request was sent."""


def _publish_trigger(target: Path, payload: dict) -> None:
    """Publish only a complete message, never overwrite an unconsumed one."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
        if os.name == "nt":
            # Windows rename fails if the destination exists. POSIX rename overwrites.
            os.rename(name, target)
            name = None
            return
        os.link(name, target)
    finally:
        # Cleanup failure after publication must never imply a failed launch.
        if name is not None:
            with suppress(OSError):
                os.unlink(name)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def default_dsh_binary() -> str | None:
    found = shutil.which("dsh") or shutil.which("dsh.cmd")
    if found:
        return found
    candidate = Path.home() / "AppData" / "Local" / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"
    if candidate.is_file():
        return str(candidate)
    return None


def build_dsh_model_patch_yaml(*, provider: str, model: str, reasoning_effort: str) -> str:
    """Build a minimal cordis --patch YAML overlay setting agent-default-model explicitly."""
    # Emit JSON-subset YAML (100% valid YAML 1.2 without needing PyYAML).
    overlay = [
        {
            "id": "agent-default-model",
            "name": "@deepseek-ai/dsh-agent-default-model",
            "config": {
                "provider": provider,
                "model": model,
                "reasoningEffort": reasoning_effort,
            },
        }
    ]
    return json.dumps(overlay, ensure_ascii=False, indent=2) + "\n"


def extract_deepseek_param_evidence(
    *,
    sessions_dir: Path | str | None = None,
    session_id: str,
    not_before_ns: int | None = None,
) -> dict[str, Any]:
    """Read ONLY `model/selection` and optional trusted cost metadata from `session.v4.jsonl.zstd` (ZERO raw reasoning)."""
    sid = (session_id or "").strip()
    empty = {
        "evidence_found": False,
        "session_id": sid,
        "observed_provider": "",
        "observed_model": "UNKNOWN",
        "observed_effort": "UNKNOWN",
        "observed_cost_cny": None,
        "evidence_ref": "",
    }
    if not sid or not _SAFE_ID.fullmatch(sid) or sid in (".", ".."):
        return empty
    root = Path(sessions_dir) if sessions_dir is not None else default_deepseek_sessions_dir()
    if not root.is_dir():
        return empty
    resolved_root = root.resolve()
    cands = {sid} if sid.startswith("session-") else {sid, f"session-{sid}"}
    try:
        matches = set()
        for directory in (resolved_root, *resolved_root.iterdir()):
            if not directory.is_dir() or directory.resolve() != directory:
                continue
            for cand in cands:
                path = directory / cand / "session.v4.jsonl.zstd"
                if path.is_file() and path.resolve() == path:
                    matches.add(path)
        if len(matches) != 1:
            return empty
        target_file = matches.pop()
        # Freshness is a rejection filter, not a substitute for an authoritative receipt.
        if not_before_ns is not None and target_file.stat().st_mtime_ns < not_before_ns:
            return empty
        raw = target_file.read_bytes()
    except (OSError, RuntimeError):
        return empty
    frames, _ = _decompress_complete_zstd_frames(raw)
    if not frames:
        return empty

    last_provider = ""
    last_model = ""
    last_effort = ""
    last_seq = 0
    observed_cost_cny: float | None = None
    usage_seq = None
    for decompressed, _ in frames:
        for ln in decompressed.decode("utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("type") or "")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if ev_type == "model/selection":
                prov = str(data.get("provider") or "").strip()
                mod = str(data.get("model") or "").strip()
                eff = str(data.get("reasoningEffort") or data.get("reasoning_effort") or "").strip().lower()
                seq = ev.get("seq")
                if not mod or type(seq) is not int or seq < 0:
                    return empty
                selection = (prov, mod, eff, seq)
                if last_model and selection != (last_provider, last_model, last_effort, last_seq):
                    return empty  # multiple selections cannot prove one charged route
                last_provider, last_model, last_effort, last_seq = selection
            elif ev_type in ("usage", "billing", "model/usage", "turn/usage", "session/cost"):
                raw_cost = data.get("cost_cny")
                if raw_cost is None:
                    raw_cost = data.get("costCny")
                if raw_cost is None:
                    raw_cost = data.get("total_cost_cny")
                if raw_cost is None:
                    continue
                seq = ev.get("seq")
                if (not last_model or type(seq) is not int or seq <= last_seq
                        or type(raw_cost) not in (int, float) or not 0 <= raw_cost < math.inf):
                    return empty
                if usage_seq is not None and (usage_seq, observed_cost_cny) != (seq, raw_cost):
                    return empty  # do not pick the last of multiple usage records
                usage_seq, observed_cost_cny = seq, float(raw_cost)

    if not last_model:
        return {**empty, "observed_cost_cny": observed_cost_cny}
    return {
        "evidence_found": True,
        "session_id": sid,
        "observed_provider": last_provider,
        "observed_model": last_model,
        "observed_effort": last_effort or "UNKNOWN",
        "observed_cost_cny": observed_cost_cny,
        "evidence_ref": f"dsh-session://{sid}#seq={last_seq}",
    }


def build_handoff_recovery_prompt(handoff: dict[str, Any]) -> str:
    """Render a minimal, public-only recovery prompt from a V1 handoff packet (zero raw reasoning)."""
    pkt = handoff.get("packet") or {}
    lines = [
        f"MeowAI 新会话交接恢复：handoff_id={handoff.get('handoff_id')} task_id={pkt.get('task_id')}",
        f"任务目标：{pkt.get('objective')}",
        f"仓库/基准 SHA：{pkt.get('repo_ref')} @ {pkt.get('base_sha')}",
        f"工作区：{pkt.get('workspace_path')} | 候选提交：{pkt.get('candidate_commit_sha') or '无'}",
        f"交接原因：{pkt.get('trigger_reason')}（{pkt.get('trigger_detail') or '安全检查点交接'}）",
        "已验证公开进度：" + ("；".join(pkt.get("verified_progress") or []) or "无"),
        "证据引用：" + ("，".join(pkt.get("evidence_refs") or []) or "无"),
        "待办事项：" + ("；".join(pkt.get("todos") or []) or "无"),
        "硬性约束：" + ("；".join(pkt.get("constraints") or []) or "无"),
        f"下一步：{pkt.get('next_step')}",
        "要求：先核对实际仓库状态与 SHA 确认一致后再继续执行，并通过 MeowAI MCP 提交真实回报。",
    ]
    return "\n".join(lines)


class DeepSeekWakeStore:
    """Persistent SQLite at-most-once launch guard & recovery ledger for DeepSeek Harness."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dsh_launches (
                        launch_key TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        attempt_id TEXT NOT NULL,
                        dispatch_id TEXT NOT NULL UNIQUE,
                        entrypoint TEXT NOT NULL,
                        requested_model TEXT NOT NULL,
                        requested_effort TEXT NOT NULL,
                        state TEXT NOT NULL,
                        reservation_id TEXT NOT NULL DEFAULT '',
                        external_session_id TEXT NOT NULL DEFAULT '',
                        exit_code INTEGER,
                        detail TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def reserve(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        entrypoint: str,
        requested_model: str,
        requested_effort: str,
    ) -> tuple[bool, dict[str, Any]]:
        key = f"{task_id}:{attempt_id}"
        now_iso = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM dsh_launches WHERE launch_key=? OR dispatch_id=? LIMIT 1",
                    (key, dispatch_id),
                ).fetchone()
                if existing is not None:
                    conn.commit()
                    return False, dict(existing)
                conn.execute(
                    """
                    INSERT INTO dsh_launches(
                        launch_key, task_id, attempt_id, dispatch_id, entrypoint,
                        requested_model, requested_effort, state, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'launching', ?, ?)
                    """,
                    (key, task_id, attempt_id, dispatch_id, entrypoint, requested_model, requested_effort, now_iso, now_iso),
                )
                row = conn.execute("SELECT * FROM dsh_launches WHERE launch_key=?", (key,)).fetchone()
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return True, dict(row)

    def delete_unlaunched(self, *, task_id: str, attempt_id: str) -> None:
        key = f"{task_id}:{attempt_id}"
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                conn.execute("DELETE FROM dsh_launches WHERE launch_key=? AND state='launching'", (key,))

    def update(
        self,
        *,
        task_id: str,
        attempt_id: str,
        state: str,
        reservation_id: str = "",
        external_session_id: str = "",
        exit_code: int | None = None,
        detail: str = "",
    ) -> dict[str, Any]:
        key = f"{task_id}:{attempt_id}"
        now_iso = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                conn.execute(
                    """
                    UPDATE dsh_launches
                    SET state=?,
                        reservation_id=CASE WHEN ? <> '' THEN ? ELSE reservation_id END,
                        external_session_id=CASE WHEN ? <> '' THEN ? ELSE external_session_id END,
                        exit_code=COALESCE(?, exit_code),
                        detail=?,
                        updated_at=?
                    WHERE launch_key=?
                    """,
                    (state, reservation_id, reservation_id, external_session_id, external_session_id, exit_code, detail[:500], now_iso, key),
                )
                row = conn.execute("SELECT * FROM dsh_launches WHERE launch_key=?", (key,)).fetchone()
        return dict(row)

    def get(self, *, task_id: str, attempt_id: str) -> dict[str, Any] | None:
        key = f"{task_id}:{attempt_id}"
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM dsh_launches WHERE launch_key=?", (key,)).fetchone()
        return dict(row) if row is not None else None

    def get_by_dispatch(self, *, dispatch_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM dsh_launches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_incomplete(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM dsh_launches WHERE state IN ('launching', 'settling', 'interrupted', 'uncertain', 'triggered_webhook') ORDER BY created_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]


class DeepSeekHarnessAdapter:
    """Thin adapter connecting V1ControlEngine + BudgetGate to DeepSeek Harness (`dsh`)."""

    def __init__(
        self,
        *,
        engine: V1ControlEngine,
        state_store: DeepSeekWakeStore,
        budget_gate: BudgetGate | None = None,
        dsh_bin: str | None = None,
        sessions_dir: Path | str | None = None,
        runner=None,
        attested_harness_runner: bool = False,
        harness_identity_probe=None,
    ) -> None:
        self.engine = engine
        self.store = state_store
        self.budget_gate = budget_gate
        self.dsh_bin = dsh_bin or default_dsh_binary()
        self.sessions_dir = Path(sessions_dir) if sessions_dir is not None else default_deepseek_sessions_dir()
        self._runner = runner
        self._attested_harness_runner = bool(attested_harness_runner)
        self._harness_identity_probe = harness_identity_probe

    def _probe_live_harness_account_ref(self) -> str | None:
        """Actively read the current DeepSeek Harness desktop/CLI login identity and compute its HMAC ref."""
        if self._harness_identity_probe is None or self.engine.collector_secret is None:
            return None
        try:
            from ..direct_quota import client_ref

            data = self._harness_identity_probe()
            if not isinstance(data, dict):
                return None
            return client_ref("harness", data, self.engine.collector_secret)
        except Exception:
            return None

    def _has_attested_harness_identity(self, *, live_probe: bool = False) -> bool:
        """Verify DeepSeek Harness login identity matches the pinned harness: account binding."""
        if self._runner is None or not self._attested_harness_runner:
            return False
        pinned = str(self.engine.expected_pool_accounts.get("deepseek") or "").strip()
        if not pinned.startswith("harness:"):
            return False
        direct_rows = self.engine.direct_rows
        if not isinstance(direct_rows, dict) or "deepseek" not in direct_rows:
            return False
        row = direct_rows.get("deepseek")
        if not isinstance(row, dict) or str(row.get("account_ref") or "") != pinned:
            return False
        if str(row.get("source") or "") != "collector:deepseek_wallet":
            return False
        if self.engine.quota_observations_path is None or self.engine.collector_secret is None:
            return False
        from .quota_collector import read_and_validate_pool_snapshot

        verdict = read_and_validate_pool_snapshot(
            self.engine.quota_observations_path,
            direct_rows=direct_rows,
            pool_id="deepseek",
            collector_secret=self.engine.collector_secret,
            now_ts=self.engine._now(),
            expected_account_ref=pinned,
            require_attested_identity=True,
            low_threshold_pct=self.engine.low_threshold_pct,
        )
        if not (bool(verdict.get("ok")) and verdict.get("availability") in ("AVAILABLE", "LOW")):
            return False
        if live_probe:
            if self._harness_identity_probe is None:
                return False
            live_ref = self._probe_live_harness_account_ref()
            if not live_ref or not hmac.compare_digest(live_ref.encode("utf-8"), pinned.encode("utf-8")):
                return False
        return True

    def is_headless_ready(self) -> bool:
        """True when headless runner is configured and passes identity attestation (when required)."""
        if self._runner is None or self.budget_gate is None or not self.dsh_bin:
            return False
        if self.engine.require_attested_quota:
            if self._harness_identity_probe is None or not self._has_attested_harness_identity(live_probe=False):
                return False
        return True

    def wake_blockers(self) -> list[str]:
        """Describe installed routes without invoking a runner or polling an account."""
        blocked = []
        profile = self.engine.profiles.get("deepseek")
        if not profile or profile.model_id not in self.engine.profiles.active_route_models:
            blocked.append("ROUTE_DISABLED")
        if not self.dsh_bin:
            blocked.append("CLIENT_MISSING")
        if self.budget_gate is None:
            blocked.append("BUDGET_GATE_REQUIRED")
        if self._runner is None or (self.engine.require_attested_quota and not self._has_attested_harness_identity()):
            blocked.append("ACCOUNT_UNVERIFIED")
        if self._runner is None:
            blocked.append("EXECUTION_ADMISSION_REQUIRED")
        return blocked

    def _validate_launchable_attempt(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Verify attempt exists in V1ControlEngine, matches (task_id, attempt_id, dispatch_id, deepseek), and is launchable."""
        clean_tid = (task_id or "").strip()
        clean_aid = (attempt_id or "").strip()
        clean_did = (dispatch_id or "").strip()
        if (not clean_tid or not clean_aid or not clean_did
                or (clean_tid, clean_aid, clean_did) != (task_id, attempt_id, dispatch_id)):
            return None, {
                "allowed": False,
                "gate": "attempt_state",
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": "task_id, attempt_id, and dispatch_id must be non-empty before launching DeepSeek Harness",
            }
        try:
            att = self.engine.get_attempt(clean_aid)
        except EngineError:
            return None, {
                "allowed": False,
                "gate": "attempt_state",
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt not found in V1 engine: {clean_aid}",
            }
        if str(att.get("task_id") or "") != clean_tid:
            return None, {
                "allowed": False,
                "gate": "attempt_state",
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt task_id mismatch: {att.get('task_id')} != {clean_tid}",
            }
        if str(att.get("dispatch_id") or "") != clean_did:
            return None, {
                "allowed": False,
                "gate": "attempt_state",
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt dispatch_id mismatch: {att.get('dispatch_id')} != {clean_did}",
            }
        if str(att.get("pool_id") or "") != "deepseek":
            return None, {
                "allowed": False,
                "gate": "attempt_state",
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt pool_id {att.get('pool_id')} != deepseek",
            }
        if att.get("cancel_requested") or not (float(att.get("lease_expires_at") or 0) > self.engine._now()):
            return None, {"allowed": False, "code": "ATTEMPT_NOT_LAUNCHABLE",
                          "gate": "attempt_state", "reason": "cancelled or expired attempt"}
        status = str(att.get("status") or "").upper()
        if status not in _LAUNCHABLE_ATTEMPT_STATUSES:
            return None, {
                "allowed": False,
                "gate": "attempt_state",
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt {clean_aid} is in non-launchable state {status}",
            }
        return att, None

    def _check_v1_pool_only(
        self,
        *,
        task_id: str,
        attempt_id: str | None = None,
        dispatch_id: str = "",
        allow_v1_override_id: str | None = None,
        require_attempt: bool = False,
        launch: tuple[str, str, str] | None = None,
    ) -> dict[str, Any]:
        v1_pool = self.engine.get_pool_state("deepseek")
        att: dict[str, Any] | None = None
        if require_attempt or attempt_id is not None:
            att, att_err = self._validate_launchable_attempt(
                task_id=task_id,
                attempt_id=attempt_id or "",
                dispatch_id=dispatch_id,
            )
            if att_err is not None:
                return {**att_err, "v1_pool": v1_pool}
            if launch is not None:
                expected = (att.get("client_entrypoint") or "deepseek_harness_headless",
                            att.get("model_id"), att.get("effort"))
                if launch != expected:
                    return {"allowed": False, "code": "ATTEMPT_PARAMETER_MISMATCH", "gate": "attempt_state",
                            "reason": "entrypoint, model or effort differs from admitted attempt", "v1_pool": v1_pool}
        eff = v1_pool.get("effective_availability", "UNKNOWN")
        if eff in ("COOLDOWN", "EXHAUSTED"):
            return {
                "allowed": False,
                "gate": "v1_pool_state",
                "code": f"QUOTA_{eff}",
                "reason": f"DeepSeek pool is {eff}",
                "v1_pool": v1_pool,
            }
        if eff == "UNKNOWN":
            if self.engine.require_attested_quota:
                return {"allowed": False, "gate": "v1_pool_state", "v1_pool": v1_pool,
                        "code": "QUOTA_EXPIRED" if v1_pool.get("expired") else "QUOTA_UNKNOWN",
                        "reason": "fresh verified DeepSeek quota required"}
            eff_ov = (allow_v1_override_id or (att.get("override_id") if att else "") or "").strip()
            if not eff_ov:
                code = "QUOTA_EXPIRED" if v1_pool.get("expired") else "QUOTA_UNKNOWN"
                return {
                    "allowed": False,
                    "gate": "v1_pool_state",
                    "code": code,
                    "reason": f"DeepSeek pool is {code}; refusing to bypass cash-pool gate without verified balance",
                    "v1_pool": v1_pool,
                }
            # Verify override against engine audit_overrides without re-consuming
            now = self.engine._now()
            with self.engine._lock:
                ov = self.engine._conn.execute(
                    "SELECT * FROM audit_overrides WHERE override_id=?",
                    (eff_ov,),
                ).fetchone()
            ov_valid = (
                ov is not None
                and str(ov["pool_id"] or "") == "deepseek"
                and str(ov["task_id"] or "") == task_id
                and float(ov["expires_at"]) > now
                and (
                    (ov["consumed_at"] is not None and str(ov["consumed_attempt_id"] or "") == (attempt_id or "") and att is not None and str(att.get("override_id") or "") == eff_ov)
                    or (ov["consumed_at"] is None and str(ov["target_attempt_id"] or "") == (attempt_id or ""))
                )
            )
            if not ov_valid:
                return {
                    "allowed": False,
                    "gate": "v1_pool_state",
                    "code": "OVERRIDE_INVALID",
                    "reason": f"audit override {eff_ov} missing, expired, or not authorized for this DeepSeek attempt",
                    "v1_pool": v1_pool,
                }
        max_slots = int(v1_pool.get("effective_max_slots", v1_pool.get("max_slots")) or 0)
        in_use = int(v1_pool.get("in_use_slots") or 0)
        already_counted = bool(
            att is not None
            and att.get("pool_id") == "deepseek"
            and att.get("status") in ("QUEUED", "DISPATCHING", "RUNNING", "RECONCILING", "SUBMITTED")
        )
        effective_other_slots = max(0, in_use - (1 if already_counted else 0))
        if max_slots <= 0 or effective_other_slots >= max_slots:
            return {
                "allowed": False,
                "gate": "v1_pool_state",
                "code": "SLOT_OCCUPIED",
                "reason": f"DeepSeek pool has no available slot ({in_use}/{max_slots})",
                "v1_pool": v1_pool,
            }
        return {"allowed": True, "gate": "v1_pool_state", "code": "OK", "reason": "v1 pool state passed", "v1_pool": v1_pool}

    def check_cash_pool_gate(
        self,
        *,
        task_id: str,
        execution_id: str,
        attempt_id: str | None = None,
        allow_v1_override_id: str | None = None,
        estimated_cost: float | None = None,
    ) -> dict[str, Any]:
        """Check-only preflight across mandatory BudgetGate cash pool AND V1 pool_states['deepseek'] (never bypasses)."""
        v1_pool = self.engine.get_pool_state("deepseek")
        if self.budget_gate is None:
            return {
                "allowed": False,
                "gate": "budget_gate",
                "code": "BUDGET_GATE_REQUIRED",
                "reason": "DeepSeek cash-pool BudgetGate is missing; fail-closed blocking dispatch",
                "v1_pool": v1_pool,
            }
        pref = self.budget_gate.preflight(
            assignee="deepseek",
            model="deepseek-v4.1-flash-1017",
            execution_id=execution_id,
            estimated_cost=estimated_cost,
        )
        if not pref.get("allow"):
            return {
                "allowed": False,
                "gate": "budget_gate",
                "code": str(pref.get("code") or "QUOTA_UNKNOWN"),
                "reason": str(pref.get("reason") or "DeepSeek cash-pool budget gate denied"),
                "v1_pool": v1_pool,
                "budget_preflight": pref,
            }
        v1_check = self._check_v1_pool_only(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=execution_id,
            allow_v1_override_id=allow_v1_override_id,
        )
        if not v1_check["allowed"]:
            return v1_check
        return {
            "allowed": True,
            "gate": "passed",
            "code": "OK",
            "reason": "cash-pool preflight passed",
            "v1_pool": v1_pool,
            "budget_preflight": pref,
        }

    def _launch_binding(
        self, *, task_id: str, attempt_id: str, workspace_path: str,
        resume_session_id: str, session_token: str | None, model_id: str, effort: str,
    ) -> _LaunchBinding:
        """Bind one local claim to the server's current attempt. Not provider attestation."""
        task = self.engine.get_task(task_id)
        att = self.engine.get_attempt(attempt_id)
        if task.get("active_attempt_id") != attempt_id or task.get("dispatch_frozen"):
            raise EngineError(403, "ATTEMPT_NOT_LAUNCHABLE", "attempt is not the current writer")
        route = DSH_MODEL_MAP.get(model_id)
        if not route or route[0] != DSH_EXECUTION_PROVIDER:
            raise EngineError(403, "ATTEMPT_PARAMETER_MISMATCH", "unapproved Harness route")

        # Resolve the admitted directory, never an unrelated caller-supplied path.
        expected = Path(att.get("workspace_path") or "")
        if (not expected.is_absolute() or str(expected).startswith(("//", "\\\\"))
                or Path(workspace_path) != expected or ".." in expected.parts):
            raise EngineError(403, "WORKSPACE_MISMATCH", "expected the admitted local workspace")
        try:
            canonical = expected.resolve(strict=True)
            status = canonical.stat()
            if canonical != expected or not canonical.is_dir():
                raise EngineError(403, "WORKSPACE_MISMATCH", "workspace redirected or missing")
        except (OSError, RuntimeError, ValueError) as exc:
            raise EngineError(403, "WORKSPACE_MISMATCH", "workspace unavailable") from exc

        session_digest = ""
        sid = att.get("session_id")
        if sid or resume_session_id or session_token is not None:
            if not sid or not session_token or not _SAFE_ID.fullmatch(resume_session_id):
                raise EngineError(403, "SESSION_MISMATCH", "resume requires an authenticated session")
            session = self.engine.get_session(sid)
            account = self.engine.expected_pool_accounts.get("deepseek")
            expires = session.get("token_expires_at") or 0
            token_hash = hashlib.sha256(session_token.encode()).hexdigest()
            if (session["status"] != "ACTIVE" or session["adapter_id"] != "deepseek_harness_adapter"
                    or not account or session["provider_account_ref"] != account
                    or session["external_session_ref"] != resume_session_id
                    or session["trust_level"] != "L3" or session["verified_model"] != model_id
                    or session["verified_effort"] != effort
                    or not math.isfinite(expires) or expires <= self.engine._now()
                    or not hmac.compare_digest(session["session_token_hash"] or "", token_hash)):
                raise EngineError(403, "SESSION_MISMATCH", "session expired or does not match this launch")
            session_digest = hashlib.sha256(json.dumps([
                sid, session["created_at"], account, token_hash, expires,
            ]).encode()).hexdigest()
        return _LaunchBinding(str(canonical), status.st_dev, status.st_ino, session_digest, *route)

    def account_scope(self, *, task_id: str, attempt_id: str, dispatch_id: str, workspace_path: str,
                      model_id: str, effort: str, prompt: str) -> LaunchScope:
        """Reconstruct at reserve and at host handoff. Never starts a client or signs its own grant."""
        entrypoint = "deepseek_harness_headless"
        check = self._check_v1_pool_only(task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id,
                                         require_attempt=True, launch=(entrypoint, model_id, effort))
        if not check["allowed"] or check["v1_pool"]["effective_availability"] != "AVAILABLE":
            raise EngineError(403, "ATTEMPT_NOT_LAUNCHABLE", "current admitted attempt and fresh quota required")
        # A new, account-only session. Resumption needs separate fresh authorization.
        binding = self._launch_binding(task_id=task_id, attempt_id=attempt_id, workspace_path=workspace_path,
                                       resume_session_id="", session_token=None, model_id=model_id, effort=effort)
        pinned = self.engine.expected_pool_accounts.get("deepseek")
        if not pinned or not self.budget_gate or (self.budget_gate._expected_pool_accounts or {}).get("deepseek") != pinned:
            raise EngineError(403, "ACCOUNT_UNVERIFIED", "expected account is not pinned")
        digest = hashlib.sha256(json.dumps([
            entrypoint, binding, effort, prompt, pinned, "new-session", "read-only", "no-fallback",
        ], separators=(",", ":")).encode()).hexdigest()
        return LaunchScope(task_id, attempt_id, dispatch_id, model_id, binding.provider, binding.model, digest)

    def trigger_attempt(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        prompt: str,
        workspace_path: str,
        entrypoint: str = "deepseek_harness_headless",
        model_id: str = "deepseek-v4.1-flash-1017",
        effort: str | None = "low",
        resume_session_id: str = "",
        session_token: str | None = None,
        permission_mode: str = "read-only",
        override_id: str | None = None,
        estimated_cost: float | None = None,
        webhook_trigger_file: Path | None = None,
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Mandatory cash-pool atomic reservation + dispatch_id dedup DeepSeek Harness trigger."""
        req_caps: list[str] = ["active_wake", "select_model"]
        if resume_session_id.strip():
            req_caps.append("resume_session")
        else:
            req_caps.append("new_session")
        if effort is not None and effort.strip():
            req_caps.append("select_effort")

        try:
            validate_client_entrypoint(
                entrypoint,
                required_capabilities=tuple(req_caps),
                model_id=model_id,
                effort=effort,
            )
        except ValueError as exc:
            msg = str(exc)
            code = msg.split(":", 1)[0]
            raise EngineError(403 if code == "CAPABILITY_UNSUPPORTED" else 422, code, msg) from exc

        # 1. Fail-closed if mandatory cash-pool BudgetGate is missing!
        if self.budget_gate is None:
            v1_pool = self.engine.get_pool_state("deepseek")
            return {
                "outcome": "GATE_BLOCKED",
                "dispatched": False,
                "gate": {
                    "allowed": False,
                    "gate": "budget_gate",
                    "code": "BUDGET_GATE_REQUIRED",
                    "reason": "DeepSeek cash-pool BudgetGate is required before every launch (headless & webhook)",
                    "v1_pool": v1_pool,
                },
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
            }

        # 2. Unconditionally validate non-empty launchable Attempt + V1 pool state BEFORE local ledger or cash-pool reservation!
        launch_check = dict(task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id,
                            allow_v1_override_id=override_id, require_attempt=True,
                            launch=(entrypoint, model_id.strip().lower(), (effort or "low").strip().lower()))
        v1_check = self._check_v1_pool_only(**launch_check)
        if not v1_check["allowed"]:
            return {
                "outcome": "GATE_BLOCKED",
                "dispatched": False,
                "gate": v1_check,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
            }

        # A callable alone supplies no proof of the active Harness identity.
        if self.engine.require_attested_quota and self._runner is not None and not self._has_attested_harness_identity():
            return {"outcome": "GATE_BLOCKED", "dispatched": False,
                    "gate": {"allowed": False, "gate": "execution_admission",
                             "code": "ACCOUNT_UNVERIFIED",
                             "reason": "Harness 登录身份尚未与查询钱包核验"}}

        if self._runner is None:
            return {
                "outcome": "GATE_BLOCKED",
                "dispatched": False,
                "gate": {
                    "allowed": False,
                    "gate": "execution_admission",
                    "code": "EXECUTION_ADMISSION_REQUIRED",
                    "reason": "DeepSeek Harness 执行账户尚未与余额账户核验，受控执行器未接入",
                },
            }

        resolved_effort = (effort or "low").strip().lower()
        binding_args = dict(task_id=task_id, attempt_id=attempt_id, workspace_path=workspace_path,
                            resume_session_id=resume_session_id, session_token=session_token,
                            model_id=model_id, effort=resolved_effort)
        try:
            binding = self._launch_binding(**binding_args)
        except EngineError as exc:
            return {"outcome": "GATE_BLOCKED", "dispatched": False,
                    "gate": {"allowed": False, "code": exc.code, "gate": "launch_binding", "reason": exc.detail}}
        workspace_path = binding.workspace

        # 3. Persistent at-most-once local launch reservation keyed by (task_id, attempt_id) AND dispatch_id
        reserved_local, existing_rec = self.store.reserve(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            entrypoint=entrypoint,
            requested_model=model_id,
            requested_effort=resolved_effort,
        )
        if not reserved_local:
            return {
                "outcome": "SUPPRESSED_DUPLICATE",
                "dispatched": False,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "reservation_id": existing_rec.get("reservation_id") or None,
                "existing_launch": existing_rec,
            }

        # 4. Transactional atomic cash-pool budget reservation keyed by dispatch_id (BOTH headless & webhook!)
        pinned_account = str(self.engine.expected_pool_accounts.get("deepseek") or "").strip()
        launch_digest = hashlib.sha256(json.dumps([
            task_id, attempt_id, dispatch_id, entrypoint, model_id, resolved_effort, binding,
            resume_session_id, permission_mode, str(webhook_trigger_file or ""), prompt, estimated_cost,
            pinned_account,
        ], separators=(",", ":")).encode()).hexdigest()
        resv = self.budget_gate.reserve(
            launch_digest=launch_digest,
            assignee="deepseek",
            model=model_id,
            execution_id=dispatch_id,
            estimated_cost=estimated_cost,
        )
        if not resv.get("allow"):
            self.store.delete_unlaunched(task_id=task_id, attempt_id=attempt_id)
            return {
                "outcome": "GATE_BLOCKED",
                "dispatched": False,
                "gate": {
                    "allowed": False,
                    "gate": "budget_gate",
                    "code": str(resv.get("code") or "QUOTA_UNKNOWN"),
                    "reason": str(resv.get("reason") or "DeepSeek cash-pool atomic reservation denied"),
                    "v1_pool": v1_check["v1_pool"],
                    "budget_reservation": resv,
                },
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
            }

        reservation_id = str(resv["reservation_id"])
        # If another process/store already reserved or committed this exact dispatch_id in BudgetGate,
        # suppress duplicate launch and NEVER release that pre-existing reservation!
        if resv.get("replayed"):
            self.store.delete_unlaunched(task_id=task_id, attempt_id=attempt_id)
            return {
                "outcome": "SUPPRESSED_DUPLICATE",
                "dispatched": False,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "reservation_id": reservation_id,
                "budget_reservation": resv,
            }

        # Persist reservation_id in local wake store BEFORE touching webhook or spawning dsh
        self.store.update(
            task_id=task_id,
            attempt_id=attempt_id,
            state="launching",
            reservation_id=reservation_id,
            detail="cash-pool budget reserved",
        )

        final_gate = self._check_v1_pool_only(**launch_check)
        if not final_gate["allowed"]:
            self.budget_gate.release(reservation_id, reason="admission_changed_before_launch")
            self.store.update(task_id=task_id, attempt_id=attempt_id, state="failed_not_started",
                              detail="admission changed before launch")
            return {"outcome": "GATE_BLOCKED", "dispatched": False, "gate": final_gate,
                    "task_id": task_id, "attempt_id": attempt_id, "dispatch_id": dispatch_id}

        claim = self.budget_gate.consume_launch(
            reservation_id, execution_id=dispatch_id, model=model_id, launch_digest=launch_digest)
        if not claim["allow"]:
            # A conflicting claim could already be executing. Never release its budget.
            if claim["code"] != "CONFLICT":
                self.budget_gate.release(reservation_id, reason="launch_claim_denied")
            self.store.update(task_id=task_id, attempt_id=attempt_id,
                              state="uncertain" if claim["code"] == "CONFLICT" else "failed_not_started",
                              detail="launch claim denied")
            return {"outcome": "UNCERTAIN" if claim["code"] == "CONFLICT" else "GATE_BLOCKED",
                    "dispatched": False, "reservation_id": reservation_id,
                    "gate": {"allowed": False, "code": claim["code"], "gate": "launch_claim",
                             "reason": "budget claim unavailable"}}

        provider, dsh_model = binding.provider, binding.model

        def verify_before_send() -> dict[str, Any] | None:
            # The launch claim spans two stores. Re-check for changes even during consumption.
            gate = self._check_v1_pool_only(**launch_check)
            if gate["allowed"]:
                try:
                    if self._launch_binding(**binding_args) != binding:
                        raise EngineError(403, "LAUNCH_BINDING_CHANGED", "admission changed before launch")
                    if self.engine.require_attested_quota and not self._has_attested_harness_identity(live_probe=True):
                        raise EngineError(403, "ACCOUNT_UNVERIFIED", "Harness 登录身份实时复核失败或与绑定账号不一致")
                    if not claim["consumed_at"] <= self.budget_gate._clock() < claim["expires_at"]:
                        raise EngineError(403, "QUOTA_EXPIRED", "launch claim expired before handoff")
                    return None
                except EngineError as exc:
                    gate = {"allowed": False, "gate": "launch_binding", "code": exc.code, "reason": exc.detail}
            released = self.budget_gate.release(reservation_id, unstarted_receipt=claim["receipt"],
                                                reason="launch_binding_changed")["released"]
            self.store.update(task_id=task_id, attempt_id=attempt_id,
                              state="failed_not_started" if released else "uncertain",
                              detail="admission changed after claim")
            return {"outcome": "GATE_BLOCKED" if released else "UNCERTAIN", "dispatched": False,
                    "reservation_id": reservation_id, "gate": gate}

        # 5A. Webhook path (reuses wake-readiness-probe.mjs trigger file; no effort/resume allowed here)
        if entrypoint == "deepseek_harness_webhook":
            if webhook_trigger_file is None:
                self.budget_gate.release(reservation_id, unstarted_receipt=claim["receipt"],
                                         reason="missing_webhook_trigger_file")
                self.store.update(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    state="failed_not_started",
                    reservation_id=reservation_id,
                    detail="missing webhook_trigger_file; budget reservation released",
                )
                raise EngineError(422, "INVALID_REQUEST", "deepseek_harness_webhook requires webhook_trigger_file")
            trigger_payload = {
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "workspace": workspace_path,
                "title": f"MeowAI {task_id[:8]}",
                "prompt": prompt,
                "provider": provider,
                "model": dsh_model,
            }
            if blocked := verify_before_send():
                return blocked
            try:
                _publish_trigger(webhook_trigger_file, trigger_payload)
            except OSError as exc:
                # Explicitly failed before webhook trigger file became visible -> safe to release reservation
                self.budget_gate.release(reservation_id, unstarted_receipt=claim["receipt"],
                                         reason=f"webhook_write_failed:{type(exc).__name__}")
                self.store.update(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    state="failed_not_started",
                    reservation_id=reservation_id,
                    detail=f"webhook trigger write failed before launch: {exc}",
                )
                raise EngineError(500, "WEBHOOK_TRIGGER_FAILED", f"写入 DeepSeek Webhook 触发文件失败：{exc}") from exc

            # Trigger written asynchronously: remote execution outcome/cost is not yet confirmed -> KEEP reservation!
            rec = self.store.update(
                task_id=task_id,
                attempt_id=attempt_id,
                state="triggered_webhook",
                reservation_id=reservation_id,
                detail="written to probe trigger file; budget reservation kept pending reconciliation",
            )
            return {
                "outcome": "TRIGGERED_WEBHOOK",
                "dispatched": True,
                "entrypoint": entrypoint,
                "reservation_id": reservation_id,
                "budget_state": "reserved",
                "launch": rec,
            }

        # 5B. Headless CLI path (`dsh --profile headless --patch <overlay> --json ...`)
        if not self.dsh_bin:
            self.budget_gate.release(reservation_id, unstarted_receipt=claim["receipt"],
                                     reason="dsh_binary_not_found")
            self.store.update(
                task_id=task_id,
                attempt_id=attempt_id,
                state="failed_not_started",
                reservation_id=reservation_id,
                detail="dsh binary not found; budget reservation released",
            )
            raise EngineError(503, "CLIENT_UNAVAILABLE", "本机未找到 DeepSeek Harness (dsh) 可执行文件")

        patch_yaml = build_dsh_model_patch_yaml(provider=provider, model=dsh_model, reasoning_effort=resolved_effort)
        patch_path = None
        try:
            try:
                fd, patch_path_str = tempfile.mkstemp(prefix="meow-dsh-patch-", suffix=".yml")
                patch_path = Path(patch_path_str)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(patch_yaml)
                # Use filesystem timestamps on both sides (Windows wall clocks can differ in precision).
                patch_written_ns = patch_path.stat().st_mtime_ns
            except OSError:
                self.budget_gate.release(reservation_id, unstarted_receipt=claim["receipt"],
                                         reason="patch_write_failed")
                rec = self.store.update(task_id=task_id, attempt_id=attempt_id,
                                        state="failed_not_started", reservation_id=reservation_id,
                                        detail="could not prepare Harness model patch")
                return {"outcome": "FAILED_NOT_STARTED", "dispatched": False,
                        "entrypoint": entrypoint, "reservation_id": reservation_id,
                        "budget_state": "released", "launch": rec}
            cmd = [
                self.dsh_bin,
                "--profile",
                "headless",
                "--patch",
                str(patch_path),
                "--json",
                "--permission-mode",
                permission_mode,
                "--approval-policy",
                "never",
            ]
            if resume_session_id.strip():
                cmd.extend(["--session-id", resume_session_id.strip()])
            cmd.append(prompt)

            if blocked := verify_before_send():
                return blocked
            run_kwargs: dict[str, Any] = {
                "cwd": workspace_path or None,
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": timeout_seconds,
                "check": False,
            }
            if self.engine.require_attested_quota:
                run_kwargs["env"] = {
                    k: v
                    for k, v in os.environ.items()
                    if not k.upper().startswith(("MEOW_", "MEOWTEAM_", "DEEPSEEK_API_KEY", "NODE_OPTIONS", "NODE_PATH"))
                }
            try:
                proc = self._runner(cmd, **run_kwargs)
            except RunnerNotStarted as exc:
                # Subprocess explicitly failed to spawn -> safe to release reservation!
                self.budget_gate.release(reservation_id, unstarted_receipt=claim["receipt"],
                                         reason=f"spawn_failed:{type(exc).__name__}")
                rec = self.store.update(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    state="failed_not_started",
                    reservation_id=reservation_id,
                    detail="subprocess failed before start; budget reservation released",
                )
                return {
                    "outcome": "FAILED_NOT_STARTED",
                    "dispatched": False,
                    "entrypoint": entrypoint,
                    "reservation_id": reservation_id,
                    "budget_state": "released",
                    "launch": rec,
                }
            except Exception as exc:
                # I/O errors can occur after launch. Do not persist command arguments.
                rec = self.store.update(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    state="uncertain",
                    reservation_id=reservation_id,
                    detail=f"runner error ({type(exc).__name__}); budget reservation preserved for reconciliation",
                )
                return {
                    "outcome": "UNCERTAIN",
                    "dispatched": True,
                    "entrypoint": entrypoint,
                    "reservation_id": reservation_id,
                    "budget_state": "reserved",
                    "launch": rec,
                }
        finally:
            if patch_path is not None:
                with suppress(OSError):
                    patch_path.unlink(missing_ok=True)

        # Accept repeated identical events, but never select one of conflicting sessions.
        observed_ids: set[str] = set()
        assistant_chunks: list[str] = []
        raw_stdout = proc.stdout or ""
        for ln in raw_stdout.splitlines():
            ln = ln.strip()
            if not ln.startswith("{"):
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                nested = ev.get("data")
                nested_id = nested.get("sessionId") if isinstance(nested, dict) else None
                for sid in (ev.get("sessionId"), ev.get("session_id"), nested_id):
                    if sid is not None:
                        observed_ids.add(sid if isinstance(sid, str) and _SAFE_ID.fullmatch(sid) else "")
                # Capture final assistant text for structured QA verdicts (never raw reasoning)
                ev_type_str = str(ev.get("type") or ev.get("event") or "").strip().lower()
                if ev_type_str in ("message", "assistant", "final", "result", "response", "text", "turn.completed"):
                    for candidate_text in (
                        ev.get("final_message"),
                        ev.get("text"),
                        ev.get("content"),
                        nested.get("text") if isinstance(nested, dict) else None,
                        nested.get("content") if isinstance(nested, dict) else None,
                    ):
                        if isinstance(candidate_text, str) and candidate_text.strip():
                            assistant_chunks.append(candidate_text)
                            break
        max_final_chars = 65536
        joined_final = assistant_chunks[-1] if assistant_chunks else ""
        final_message_truncated = len(joined_final) > max_final_chars
        final_message = joined_final[:max_final_chars]
        observed_session_id = next(iter(observed_ids)) if len(observed_ids) == 1 else ""
        if resume_session_id and observed_session_id != resume_session_id:
            observed_session_id = ""

        final_state = "settling" if proc.returncode == 0 else "uncertain"
        rec = self.store.update(
            task_id=task_id,
            attempt_id=attempt_id,
            state=final_state,
            reservation_id=reservation_id,
            external_session_id=observed_session_id,
            exit_code=proc.returncode,
            detail=f"runner exit code {proc.returncode}",
        )

        # 6. Extract trusted parameter & cost evidence from session.v4.jsonl.zstd (or UNKNOWN if absent)
        ev = extract_deepseek_param_evidence(sessions_dir=self.sessions_dir, session_id=observed_session_id,
                                             not_before_ns=patch_written_ns)
        param_res = self.engine.record_attempt_param_evidence(
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            observed_model=ev["observed_model"] if ev["evidence_found"] else None,
            observed_effort=ev["observed_effort"] if ev["evidence_found"] else None,
            observed_provider=ev["observed_provider"],
            evidence_ref=ev["evidence_ref"],
            source="deepseek_harness_adapter",
        )

        # A successful exit alone is not settlement. Session-wide usage cannot be
        # attributed to the newest turn of a resumed session without a per-turn receipt.
        verdict = param_res["param_verification"]
        cost = ev.get("observed_cost_cny")
        post_identity_ok = (
            not self.engine.require_attested_quota
            or self._has_attested_harness_identity(live_probe=True)
        )
        accepted_models = (model_id, dsh_model, "deepseek-v4.1-flash-1214")
        if (not observed_session_id or resume_session_id or ev.get("session_id") != observed_session_id
                or ev.get("observed_model") not in accepted_models
                or verdict["status"] != "MATCHED" or verdict.get("provider_matched") is not True
                or not post_identity_ok
                or type(cost) not in (int, float) or not 0 <= cost < math.inf):
            rec = self.store.update(task_id=task_id, attempt_id=attempt_id, state="uncertain",
                                    detail="session, route or usage unverified; reconciliation required")
            return {"outcome": "UNCERTAIN", "dispatched": True, "entrypoint": entrypoint,
                    "external_session_id": observed_session_id, "exit_code": proc.returncode,
                    "reservation_id": reservation_id, "budget_state": "reserved", "budget_commit": None,
                    "launch": rec, "param_evidence": ev, "param_verification": param_res["param_verification"],
                    "stop_confirmation": None}

        # 7. Budget settlement & platform-controlled stop confirmation:
        #    - Clean success requires matched parameters and an observed amount; never estimate completion.
        #    - Non-zero exit (uncertain): KEEP reservation for reconciliation (NEVER release!)
        stop_conf: dict[str, Any] | None = None
        budget_commit: dict[str, Any] | None = None
        budget_state = "reserved"
        if proc.returncode == 0:
            budget_commit = self.budget_gate.commit(reservation_id, actual_cost=cost)
            budget_state = "committed" if budget_commit.get("committed") else "reserved"
            stop_cred = self.engine.issue_runner_stop_credential(
                adapter_id="deepseek_harness_adapter",
                task_id=task_id,
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
            )
            stop_conf = self.engine.record_attempt_stop_confirmation(
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                client_state="STOPPED",
                evidence_ref=f"dsh-exit://{observed_session_id or attempt_id}#rc={proc.returncode}",
                adapter_token=stop_cred["adapter_token"],
            )
            rec = self.store.update(task_id=task_id, attempt_id=attempt_id,
                                    state="completed" if budget_state == "committed" else "uncertain",
                                    detail="settled" if budget_state == "committed" else "settlement pending")
        return {
            "outcome": "COMPLETED" if budget_state == "committed" else "UNCERTAIN",
            "dispatched": True,
            "entrypoint": entrypoint,
            "external_session_id": observed_session_id,
            "exit_code": proc.returncode,
            "reservation_id": reservation_id,
            "budget_state": budget_state,
            "budget_commit": budget_commit,
            "launch": rec,
            "param_evidence": ev,
            "param_verification": param_res["param_verification"],
            "stop_confirmation": stop_conf,
            "final_message": final_message,
            "final_message_truncated": final_message_truncated,
        }

    def reconcile_after_restart(self) -> list[dict[str, Any]]:
        """Reconcile any interrupted/uncertain local launch against V1ControlEngine (never auto-relaunch or drop reservations!)."""
        reconciled: list[dict[str, Any]] = []
        for rec in self.store.list_incomplete():
            tid = rec["task_id"]
            aid = rec["attempt_id"]
            resv_id = str(rec.get("reservation_id") or "")
            try:
                att = self.engine.get_attempt(aid)
            except EngineError:
                updated = self.store.update(task_id=tid, attempt_id=aid, state="orphaned", detail="attempt not found in V1 DB")
                reconciled.append({
                    "launch": updated,
                    "action": "marked_orphaned",
                    "relaunched": False,
                    "reservation_id": resv_id or None,
                    "budget_reservation_preserved": bool(resv_id),
                })
                continue

            att_status = att["status"]
            if att_status in ("SUBMITTED", "VERIFIED", "FAILED", "CANCELLED"):
                updated = self.store.update(
                    task_id=tid,
                    attempt_id=aid,
                    state=f"reconciled_{att_status.lower()}",
                    detail=f"platform attempt already {att_status}; duplicate launch suppressed",
                )
                reconciled.append({
                    "launch": updated,
                    "attempt_status": att_status,
                    "action": "reconciled_from_platform",
                    "relaunched": False,
                    "reservation_id": resv_id or None,
                    "budget_reservation_preserved": bool(resv_id),
                })
            else:
                self.engine.hold_uncertain_dispatch(
                    attempt_id=aid, dispatch_id=rec["dispatch_id"], source="deepseek_adapter",
                )
                updated = self.store.update(
                    task_id=tid,
                    attempt_id=aid,
                    state="reconciling_held",
                    detail="attempt moved to RECONCILING on restart; single-writer lease & budget reservation preserved",
                )
                reconciled.append({
                    "launch": updated,
                    "attempt_status": "RECONCILING",
                    "action": "held_reconciling",
                    "relaunched": False,
                    "reservation_id": resv_id or None,
                    "budget_reservation_preserved": bool(resv_id),
                })
        return reconciled
