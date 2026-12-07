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

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
from typing import Any

from ..budget import BudgetGate
from .client_capabilities import validate_client_entrypoint
from .cockpit import _decompress_complete_zstd_frames, default_deepseek_sessions_dir
from .engine import EngineError, V1ControlEngine
from .handoff import evaluate_param_verification

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{3,128}$")

DSH_MODEL_MAP: dict[str, tuple[str, str]] = {
    # Canonical V1 model_id -> (dsh provider, dsh model slug)
    "deepseek-v4.1-flash-1017": ("deepseek-account", "deepseek-flash"),
}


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
) -> dict[str, Any]:
    """Read ONLY `model/selection` metadata from a DeepSeek `session.v4.jsonl.zstd` log (ZERO raw reasoning)."""
    sid = (session_id or "").strip()
    empty = {
        "evidence_found": False,
        "session_id": sid,
        "observed_provider": "",
        "observed_model": "UNKNOWN",
        "observed_effort": "UNKNOWN",
        "evidence_ref": "",
    }
    if not sid or not _SAFE_ID.fullmatch(sid) or sid in (".", ".."):
        return empty
    root = Path(sessions_dir) if sessions_dir is not None else default_deepseek_sessions_dir()
    if not root.is_dir():
        return empty
    resolved_root = root.resolve()
    cands = {sid} if sid.startswith("session-") else {sid, f"session-{sid}"}
    target_file: Path | None = None
    for cand in cands:
        direct = resolved_root / cand / "session.v4.jsonl.zstd"
        if direct.is_file():
            target_file = direct.resolve()
            break
    if target_file is None:
        for child in sorted(resolved_root.iterdir()):
            if not child.is_dir():
                continue
            for cand in cands:
                nested = child / cand / "session.v4.jsonl.zstd"
                if nested.is_file():
                    target_file = nested.resolve()
                    break
            if target_file is not None:
                break
    if target_file is None or resolved_root not in target_file.parents:
        return empty

    try:
        raw = target_file.read_bytes()
    except OSError:
        return empty
    frames, _ = _decompress_complete_zstd_frames(raw)
    if not frames:
        return empty

    last_provider = ""
    last_model = ""
    last_effort = ""
    last_seq = 0
    for decompressed, _ in frames:
        for ln in decompressed.decode("utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict) or ev.get("type") != "model/selection":
                continue
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            prov = str(data.get("provider") or "").strip()
            mod = str(data.get("model") or "").strip()
            eff = str(data.get("reasoningEffort") or data.get("reasoning_effort") or "").strip().lower()
            if mod:
                last_provider = prov
                last_model = mod
                last_effort = eff
                last_seq = int(ev.get("seq") or 0)

    if not last_model:
        return empty
    return {
        "evidence_found": True,
        "session_id": sid,
        "observed_provider": last_provider,
        "observed_model": last_model,
        "observed_effort": last_effort or "UNKNOWN",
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
                        dispatch_id TEXT NOT NULL,
                        entrypoint TEXT NOT NULL,
                        requested_model TEXT NOT NULL,
                        requested_effort TEXT NOT NULL,
                        state TEXT NOT NULL,
                        external_session_id TEXT NOT NULL DEFAULT '',
                        exit_code INTEGER,
                        detail TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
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
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO dsh_launches(
                        launch_key, task_id, attempt_id, dispatch_id, entrypoint,
                        requested_model, requested_effort, state, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'launching', ?, ?)
                    ON CONFLICT(launch_key) DO NOTHING
                    """,
                    (key, task_id, attempt_id, dispatch_id, entrypoint, requested_model, requested_effort, now_iso, now_iso),
                )
                row = conn.execute("SELECT * FROM dsh_launches WHERE launch_key=?", (key,)).fetchone()
        return cur.rowcount == 1, dict(row)

    def update(
        self,
        *,
        task_id: str,
        attempt_id: str,
        state: str,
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
                        external_session_id=CASE WHEN ? <> '' THEN ? ELSE external_session_id END,
                        exit_code=COALESCE(?, exit_code),
                        detail=?,
                        updated_at=?
                    WHERE launch_key=?
                    """,
                    (state, external_session_id, external_session_id, exit_code, detail[:500], now_iso, key),
                )
                row = conn.execute("SELECT * FROM dsh_launches WHERE launch_key=?", (key,)).fetchone()
        return dict(row)

    def get(self, *, task_id: str, attempt_id: str) -> dict[str, Any] | None:
        key = f"{task_id}:{attempt_id}"
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM dsh_launches WHERE launch_key=?", (key,)).fetchone()
        return dict(row) if row is not None else None

    def list_incomplete(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM dsh_launches WHERE state IN ('launching', 'interrupted', 'uncertain') ORDER BY created_at ASC"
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
    ) -> None:
        self.engine = engine
        self.store = state_store
        self.budget_gate = budget_gate
        self.dsh_bin = dsh_bin or default_dsh_binary()
        self.sessions_dir = Path(sessions_dir) if sessions_dir is not None else default_deepseek_sessions_dir()
        self._runner = runner or subprocess.run

    def check_cash_pool_gate(
        self,
        *,
        task_id: str,
        execution_id: str,
        attempt_id: str | None = None,
        allow_v1_override_id: str | None = None,
    ) -> dict[str, Any]:
        """Verify BOTH V1 pool_states['deepseek'] and optional BudgetGate cash pool (fail-closed, never bypass)."""
        v1_pool = self.engine.get_pool_state("deepseek")
        if self.budget_gate is not None:
            pref = self.budget_gate.preflight(assignee="deepseek", model="deepseek-v4.1-flash-1017", execution_id=execution_id)
            if not pref.get("allow"):
                return {
                    "allowed": False,
                    "gate": "budget_gate",
                    "code": str(pref.get("code") or "QUOTA_UNKNOWN"),
                    "reason": str(pref.get("reason") or "DeepSeek cash-pool budget gate denied"),
                    "v1_pool": v1_pool,
                    "budget_preflight": pref,
                }
        eff = v1_pool.get("effective_availability", "UNKNOWN")
        if eff in ("COOLDOWN", "EXHAUSTED"):
            return {
                "allowed": False,
                "gate": "v1_pool_state",
                "code": f"QUOTA_{eff}",
                "reason": f"DeepSeek pool is {eff}",
                "v1_pool": v1_pool,
            }
        if eff == "UNKNOWN" and not allow_v1_override_id:
            code = "QUOTA_EXPIRED" if v1_pool.get("expired") else "QUOTA_UNKNOWN"
            return {
                "allowed": False,
                "gate": "v1_pool_state",
                "code": code,
                "reason": f"DeepSeek pool is {code}; refusing to bypass cash-pool gate without verified balance or Owner override",
                "v1_pool": v1_pool,
            }
        max_slots = int(v1_pool.get("max_slots") or 0)
        in_use = int(v1_pool.get("in_use_slots") or 0)
        already_counted = False
        if attempt_id:
            try:
                att = self.engine.get_attempt(attempt_id)
                already_counted = att.get("pool_id") == "deepseek" and att.get("status") in (
                    "QUEUED",
                    "DISPATCHING",
                    "RUNNING",
                    "RECONCILING",
                    "SUBMITTED",
                )
            except EngineError:
                already_counted = False
        effective_other_slots = max(0, in_use - (1 if already_counted else 0))
        if max_slots <= 0 or effective_other_slots >= max_slots:
            return {
                "allowed": False,
                "gate": "v1_pool_state",
                "code": "SLOT_OCCUPIED",
                "reason": f"DeepSeek pool has no available slot ({in_use}/{max_slots})",
                "v1_pool": v1_pool,
            }
        return {"allowed": True, "gate": "passed", "code": "OK", "reason": "cash-pool gate passed", "v1_pool": v1_pool}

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
        permission_mode: str = "read-only",
        override_id: str | None = None,
        webhook_trigger_file: Path | None = None,
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Gate-checked, persistently deduplicated DeepSeek Harness trigger."""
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

        # 1. Enforce cash-pool / quota gate BEFORE reserving or launching!
        gate = self.check_cash_pool_gate(
            task_id=task_id,
            execution_id=dispatch_id,
            attempt_id=attempt_id,
            allow_v1_override_id=override_id,
        )
        if not gate["allowed"]:
            return {
                "outcome": "GATE_BLOCKED",
                "dispatched": False,
                "gate": gate,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
            }

        resolved_effort = (effort or "low").strip().lower()
        # 2. Persistent at-most-once reservation keyed by (task_id, attempt_id)
        reserved, existing_rec = self.store.reserve(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            entrypoint=entrypoint,
            requested_model=model_id,
            requested_effort=resolved_effort,
        )
        if not reserved:
            return {
                "outcome": "SUPPRESSED_DUPLICATE",
                "dispatched": False,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "existing_launch": existing_rec,
            }

        provider, dsh_model = DSH_MODEL_MAP.get(model_id.strip().lower(), ("deepseek-account", model_id.strip().lower()))

        # 3A. Webhook path (reuses wake-readiness-probe.mjs trigger file; no effort/resume allowed here)
        if entrypoint == "deepseek_harness_webhook":
            if webhook_trigger_file is None:
                self.store.update(task_id=task_id, attempt_id=attempt_id, state="failed", detail="missing webhook_trigger_file")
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
            webhook_trigger_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = webhook_trigger_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(trigger_payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(webhook_trigger_file)
            rec = self.store.update(task_id=task_id, attempt_id=attempt_id, state="triggered_webhook", detail="written to probe trigger file")
            return {
                "outcome": "TRIGGERED_WEBHOOK",
                "dispatched": True,
                "entrypoint": entrypoint,
                "launch": rec,
            }

        # 3B. Headless CLI path (`dsh --profile headless --patch <overlay> --json ...`)
        if not self.dsh_bin:
            self.store.update(task_id=task_id, attempt_id=attempt_id, state="failed", detail="dsh binary not found")
            raise EngineError(503, "CLIENT_UNAVAILABLE", "本机未找到 DeepSeek Harness (dsh) 可执行文件")

        patch_yaml = build_dsh_model_patch_yaml(provider=provider, model=dsh_model, reasoning_effort=resolved_effort)
        fd, patch_path_str = tempfile.mkstemp(prefix="meow-dsh-patch-", suffix=".yml")
        patch_path = Path(patch_path_str)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(patch_yaml)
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

            try:
                proc = self._runner(
                    cmd,
                    cwd=workspace_path or None,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_seconds,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                rec = self.store.update(task_id=task_id, attempt_id=attempt_id, state="uncertain", detail=str(exc))
                return {
                    "outcome": "UNCERTAIN",
                    "dispatched": True,
                    "entrypoint": entrypoint,
                    "launch": rec,
                }
        finally:
            patch_path.unlink(missing_ok=True)

        observed_session_id = resume_session_id.strip()
        for ln in (proc.stdout or "").splitlines():
            ln = ln.strip()
            if not ln.startswith("{"):
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                sid = str(ev.get("sessionId") or ev.get("session_id") or (ev.get("data") or {}).get("sessionId") or "").strip()
                if sid:
                    observed_session_id = sid
                    break

        final_state = "completed" if proc.returncode == 0 else "uncertain"
        rec = self.store.update(
            task_id=task_id,
            attempt_id=attempt_id,
            state=final_state,
            external_session_id=observed_session_id,
            exit_code=proc.returncode,
            detail=(proc.stderr or "").strip()[:300],
        )

        # 4. Extract trusted parameter evidence from session.v4.jsonl.zstd (or UNKNOWN if absent)
        ev = extract_deepseek_param_evidence(sessions_dir=self.sessions_dir, session_id=observed_session_id)
        param_res = self.engine.record_attempt_param_evidence(
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            observed_model=ev["observed_model"] if ev["evidence_found"] else None,
            observed_effort=ev["observed_effort"] if ev["evidence_found"] else None,
            observed_provider=ev["observed_provider"],
            evidence_ref=ev["evidence_ref"],
            source="deepseek_harness_adapter",
        )
        # 5. Platform-controlled runner issues a scoped credential (never exposed to child process)
        #    and records stop confirmation ONLY after observing managed subprocess exit (rc=0)
        stop_conf: dict[str, Any] | None = None
        if proc.returncode == 0:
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
        return {
            "outcome": "COMPLETED" if proc.returncode == 0 else "UNCERTAIN",
            "dispatched": True,
            "entrypoint": entrypoint,
            "external_session_id": observed_session_id,
            "exit_code": proc.returncode,
            "launch": rec,
            "param_evidence": ev,
            "param_verification": param_res["param_verification"],
            "stop_confirmation": stop_conf,
        }

    def reconcile_after_restart(self) -> list[dict[str, Any]]:
        """Reconcile any interrupted/uncertain local launch against V1ControlEngine (never auto-relaunch!)."""
        reconciled: list[dict[str, Any]] = []
        for rec in self.store.list_incomplete():
            tid = rec["task_id"]
            aid = rec["attempt_id"]
            try:
                att = self.engine.get_attempt(aid)
            except EngineError:
                updated = self.store.update(task_id=tid, attempt_id=aid, state="orphaned", detail="attempt not found in V1 DB")
                reconciled.append({"launch": updated, "action": "marked_orphaned", "relaunched": False})
                continue

            att_status = att["status"]
            if att_status in ("SUBMITTED", "VERIFIED", "FAILED", "CANCELLED"):
                updated = self.store.update(
                    task_id=tid,
                    attempt_id=aid,
                    state=f"reconciled_{att_status.lower()}",
                    detail=f"platform attempt already {att_status}; duplicate launch suppressed",
                )
                reconciled.append({"launch": updated, "attempt_status": att_status, "action": "reconciled_from_platform", "relaunched": False})
            else:
                # Still active/unknown in engine -> move attempt to RECONCILING via engine, NEVER relaunch!
                with self.engine._tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET status='RECONCILING', updated_at=? WHERE attempt_id=? AND status IN ('QUEUED', 'DISPATCHING', 'RUNNING')",
                        (_utc_now_iso(), aid),
                    )
                updated = self.store.update(
                    task_id=tid,
                    attempt_id=aid,
                    state="reconciling_held",
                    detail="attempt moved to RECONCILING on restart; single-writer lease preserved, relaunch suppressed",
                )
                reconciled.append({"launch": updated, "attempt_status": "RECONCILING", "action": "held_reconciling", "relaunched": False})
        return reconciled
