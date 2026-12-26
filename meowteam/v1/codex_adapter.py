"""Thin local Codex CLI (`codex.exe exec`) adapter over the shared V1 handoff contract.

Strict separation guarantees:
1. `codex_cli_exec` (local `codex.exe exec` / `exec resume` subprocess) is strictly
   separated from `chatgpt_desktop_session` (current ChatGPT/Codex desktop session).
   Requesting active wake, new session, or model/effort selection on
   `chatgpt_desktop_session` is ALWAYS rejected with `403 CAPABILITY_UNSUPPORTED` —
   NEVER silently redirected to `codex_cli_exec`!
2. Reuses `meowteam/codex_wake.py`'s safety model (read-only sandbox, `--ask-for-approval never`,
   token passed ONLY via environment variable, persistent SQLite at-most-once launch guard).
3. Reads real executed `(model, effort)` strictly from persisted `rollout-*-<thread_id>.jsonl`
   `turn_context` records (ZERO `encrypted_content` read or returned; unverifiable -> `UNKNOWN`).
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
import sys
from typing import Any

from .. import codex_wake
from .client_capabilities import validate_client_entrypoint
from .cockpit import default_codex_sessions_dir
from .engine import EngineError, V1ControlEngine

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{3,128}$")
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_LAUNCHABLE_ATTEMPT_STATUSES = ("QUEUED", "DISPATCHING")
_FINAL_MESSAGE_LIMIT = 12000


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def find_bundled_codex_exe() -> Path | None:
    """Locate local bundled `codex.exe` via env var, PATH, or Windows Appx package metadata."""
    env_exe = os.environ.get("MEOW_CODEX_EXE", "").strip()
    if env_exe and Path(env_exe).is_file():
        return Path(env_exe).resolve()
    found = shutil.which("codex") or shutil.which("codex.exe")
    if found and Path(found).is_file():
        return Path(found).resolve()
    if os.name == "nt":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1 -ExpandProperty InstallLocation)",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            install_loc = (proc.stdout or "").strip()
            if install_loc:
                cand = Path(install_loc) / "app" / "resources" / "codex.exe"
                if cand.is_file():
                    return cand.resolve()
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def extract_codex_param_evidence(
    *,
    sessions_dir: Path | str | None = None,
    thread_id: str,
) -> dict[str, Any]:
    """Extract ONLY `turn_context.model` and `turn_context.effort` from `rollout-*.jsonl` (ZERO encrypted_content)."""
    tid = (thread_id or "").strip()
    empty = {
        "evidence_found": False,
        "thread_id": tid,
        "observed_provider": "openai_plus",
        "observed_model": "UNKNOWN",
        "observed_effort": "UNKNOWN",
        "evidence_ref": "",
    }
    if not tid or not _SAFE_ID.fullmatch(tid) or tid in (".", ".."):
        return empty
    root = Path(sessions_dir) if sessions_dir is not None else default_codex_sessions_dir()
    if not root.is_dir():
        return empty
    resolved_root = root.resolve()
    matches: list[Path] = []
    try:
        for p in resolved_root.rglob(f"rollout-*{tid}.jsonl"):
            if not p.name.endswith(f"-{tid}.jsonl"):
                continue
            rp = p.resolve()
            if resolved_root in rp.parents and rp.is_file():
                matches.append(rp)
    except OSError:
        return empty
    if not matches:
        return empty
    # A thread with ambiguous matching files is not evidence for a specific turn.
    if len(matches) != 1:
        return empty

    last_model = ""
    last_effort = ""
    turn_idx = 0
    try:
        with matches[0].open(encoding="utf-8", errors="replace") as stream:
            for idx, line in enumerate(stream, 1):
                if '"turn_context"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "turn_context":
                    continue
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                last_model = str(payload.get("model") or "").strip()
                last_effort = str(payload.get("effort") or payload.get("reasoning_effort") or "").strip().lower()
                turn_idx = idx
    except OSError:
        return empty

    if not last_model:
        return empty
    return {
        "evidence_found": True,
        "thread_id": tid,
        "observed_provider": "openai_plus",
        "observed_model": last_model,
        "observed_effort": last_effort or "UNKNOWN",
        "evidence_ref": f"codex-rollout://{tid}#line={turn_idx}",
    }


def _codex_turn_receipt(stdout: str, resume_id: str) -> tuple[str, str, bool]:
    """Read one exec --json turn. A process exit is not a turn-completion event."""
    thread_id, message = "", ""
    explicit_final = False
    phase, valid, unique_thread = "initial", True, True
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            valid = False
            continue
        typ = event.get("type") if isinstance(event, dict) else None
        if not isinstance(typ, str):
            valid = False
        elif typ == "thread.started":
            tid = event.get("thread_id")
            if phase != "initial" or not isinstance(tid, str) or not _SAFE_ID.fullmatch(tid) or tid in (".", ".."):
                unique_thread = False
            else:
                thread_id = tid
            phase = "thread"
        elif typ == "turn.started":
            valid = valid and phase == "thread"
            phase = "turn"
        elif typ == "turn.completed":
            valid = valid and phase == "turn"
            phase = "completed"
        elif typ in ("turn.failed", "error"):
            valid = False
        elif typ == "item.completed":
            valid = valid and phase == "turn"
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                # Newer exec events distinguish commentary/partial answers from
                # terminal answers. Legacy clients omit phase; retain their
                # last-message fallback, but never override an explicit final.
                item_phase = item.get("phase")
                if item_phase == "final_answer":
                    explicit_final = True
                    message = item["text"].strip()
                elif item_phase is None and not explicit_final:
                    message = item["text"].strip()
    if not unique_thread or (resume_id and thread_id != resume_id):
        thread_id = ""
    return thread_id, message, bool(thread_id and valid and phase == "completed")


def build_codex_handoff_prompt(handoff: dict[str, Any]) -> str:
    """Render a minimal, public-only recovery prompt from a V1 handoff packet."""
    pkt = handoff.get("packet") or {}
    lines = [
        f"MeowAI Codex CLI 新会话交接恢复：handoff_id={handoff.get('handoff_id')} task_id={pkt.get('task_id')}",
        f"任务目标：{pkt.get('objective')}",
        f"仓库/基准 SHA：{pkt.get('repo_ref')} @ {pkt.get('base_sha')}",
        f"工作区：{pkt.get('workspace_path')} | 候选提交：{pkt.get('candidate_commit_sha') or '无'}",
        f"交接原因：{pkt.get('trigger_reason')}（{pkt.get('trigger_detail') or '安全检查点交接'}）",
        "已验证公开进度：" + ("；".join(pkt.get("verified_progress") or []) or "无"),
        "证据引用：" + ("，".join(pkt.get("evidence_refs") or []) or "无"),
        "待办事项：" + ("；".join(pkt.get("todos") or []) or "无"),
        "硬性约束：" + ("；".join(pkt.get("constraints") or []) or "无"),
        f"下一步：{pkt.get('next_step')}",
        "要求：先确认仓库 HEAD/SHA 与交接包一致后再继续，按要求提交真实回报。",
    ]
    return "\n".join(lines)


class CodexWakeStore:
    """Persistent SQLite at-most-once launch ledger for local Codex CLI executions."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS codex_launches (
                        launch_key TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        attempt_id TEXT NOT NULL,
                        dispatch_id TEXT NOT NULL,
                        entrypoint TEXT NOT NULL,
                        requested_model TEXT NOT NULL,
                        requested_effort TEXT NOT NULL,
                        state TEXT NOT NULL,
                        thread_id TEXT NOT NULL DEFAULT '',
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
                    INSERT INTO codex_launches(
                        launch_key, task_id, attempt_id, dispatch_id, entrypoint,
                        requested_model, requested_effort, state, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'launching', ?, ?)
                    ON CONFLICT(launch_key) DO NOTHING
                    """,
                    (key, task_id, attempt_id, dispatch_id, entrypoint, requested_model, requested_effort, now_iso, now_iso),
                )
                row = conn.execute("SELECT * FROM codex_launches WHERE launch_key=?", (key,)).fetchone()
        return cur.rowcount == 1, dict(row)

    def update(
        self,
        *,
        task_id: str,
        attempt_id: str,
        state: str,
        thread_id: str = "",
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
                    UPDATE codex_launches
                    SET state=?,
                        thread_id=CASE WHEN ? <> '' THEN ? ELSE thread_id END,
                        exit_code=COALESCE(?, exit_code),
                        detail=?,
                        updated_at=?
                    WHERE launch_key=?
                    """,
                    (state, thread_id, thread_id, exit_code, detail[:500], now_iso, key),
                )
                row = conn.execute("SELECT * FROM codex_launches WHERE launch_key=?", (key,)).fetchone()
        return dict(row)

    def list_incomplete(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM codex_launches WHERE state IN ('launching', 'interrupted', 'uncertain') ORDER BY created_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def build_codex_exec_command(
    *,
    codex_exe: Path | str,
    model_id: str,
    effort: str,
    prompt: str,
    workspace_path: str = "",
    resume_thread_id: str = "",
    bridge_port: int | None = None,
    bridge_role: str = "codex",
    sandbox_mode: str = "read-only",
    allow_readonly_shell: bool = False,
) -> list[str]:
    """Construct a safe non-interactive `codex.exe exec` command with explicit model & effort."""
    cmd: list[str] = [
        str(codex_exe),
        "--ask-for-approval",
        "never",
        "-m",
        model_id.strip().lower(),
        "-c",
        f'model_reasoning_effort="{effort.strip().lower()}"',
    ]
    if bridge_port is not None:
        gateway_args = [
            "-B",
            "-E",
            str(_PROJECT_ROOT / "Mcp-MeowAI.py"),
            "--role",
            bridge_role,
            "--port",
            str(int(bridge_port)),
        ]
        server = "mcp_servers.meowai_codex"
        if not allow_readonly_shell:
            cmd.extend(["-c", "features.shell_tool=false"])
        cmd.extend(
            [
                "-c",
                f"{server}.command={json.dumps(sys.executable)}",
                "-c",
                f"{server}.args={json.dumps(gateway_args)}",
                "-c",
                f'{server}.env_vars=["{codex_wake.TOKEN_NAME}"]',
                "-c",
                f'{server}.enabled_tools=["claim_task","request_decision","submit_report"]',
                "-c",
                f"{server}.required=true",
            ]
        )

    # exec owns the workspace and sandbox overrides; put them BEFORE resume, otherwise
    # Codex reuses the previous session's working directory and permissions.
    cmd.extend(["exec", "--sandbox", sandbox_mode])
    if workspace_path.strip():
        cmd.extend(["-C", workspace_path.strip()])
    if resume_thread_id.strip():
        cmd.extend(["resume", "--json", "--skip-git-repo-check", "--", resume_thread_id.strip(), prompt])
    else:
        cmd.extend(["--json", "--skip-git-repo-check", "--", prompt])
    return cmd


class CodexCliAdapter:
    """Thin adapter for local Codex CLI (`codex_cli_exec`), strictly separate from `chatgpt_desktop_session`."""

    def __init__(
        self,
        *,
        engine: V1ControlEngine,
        state_store: CodexWakeStore,
        codex_exe: Path | str | None = None,
        sessions_dir: Path | str | None = None,
        runner=None,
    ) -> None:
        self.engine = engine
        self.store = state_store
        self.codex_exe = Path(codex_exe) if codex_exe is not None else find_bundled_codex_exe()
        self.sessions_dir = Path(sessions_dir) if sessions_dir is not None else default_codex_sessions_dir()
        self._runner = runner

    def _verify_engine_override(
        self,
        *,
        override_id: str,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        attempt_row: dict[str, Any],
    ) -> tuple[bool, str]:
        """Verify an audit_overrides record against V1ControlEngine without re-consuming it."""
        ov_id = (override_id or "").strip()
        if not ov_id:
            return False, "missing override_id"
        now = self.engine._now()
        with self.engine._lock:
            ov = self.engine._conn.execute(
                "SELECT * FROM audit_overrides WHERE override_id=?",
                (ov_id,),
            ).fetchone()
        if ov is None:
            return False, f"audit override not found: {ov_id}"
        if str(ov["pool_id"] or "") != "work_codex":
            return False, f"audit override pool mismatch: {ov['pool_id']} != work_codex"
        if str(ov["task_id"] or "") != task_id:
            return False, f"audit override task mismatch: {ov['task_id']} != {task_id}"
        if float(ov["expires_at"]) <= now:
            return False, f"audit override expired: {ov_id}"

        att_ov = str(attempt_row.get("override_id") or "").strip()
        if att_ov and att_ov != ov_id:
            return False, f"attempt bound to different override_id: {att_ov} != {ov_id}"

        consumed_at = ov["consumed_at"]
        consumed_att = str(ov["consumed_attempt_id"] or "").strip()
        target_att = str(ov["target_attempt_id"] or "").strip()

        if consumed_at is not None:
            # Already consumed by engine: valid ONLY for the exact attempt & dispatch it authorized (never re-consumed).
            if consumed_att != attempt_id or att_ov != ov_id:
                return False, f"audit override {ov_id} already consumed for another attempt ({consumed_att or 'unknown'})"
            return True, "verified engine-consumed override for this attempt"

        # Unconsumed override: must explicitly authorize this specific attempt (never re-consumed by adapter).
        if target_att and target_att == attempt_id:
            return True, "verified unconsumed attempt-scoped override"
        return False, f"audit override {ov_id} is not authorized for attempt {attempt_id} / dispatch {dispatch_id}"

    def _validate_launchable_attempt(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Verify attempt exists in V1ControlEngine, matches (task_id, attempt_id, dispatch_id, work_codex), and is launchable."""
        clean_tid = (task_id or "").strip()
        clean_aid = (attempt_id or "").strip()
        clean_did = (dispatch_id or "").strip()
        if not clean_tid or not clean_aid or not clean_did:
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": "task_id, attempt_id, and dispatch_id must be non-empty before launching Codex CLI",
            }
        try:
            att = self.engine.get_attempt(clean_aid)
        except EngineError:
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt not found in V1 engine: {clean_aid}",
            }
        if str(att.get("task_id") or "") != clean_tid:
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt task_id mismatch: {att.get('task_id')} != {clean_tid}",
            }
        if str(att.get("dispatch_id") or "") != clean_did:
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt dispatch_id mismatch: {att.get('dispatch_id')} != {clean_did}",
            }
        if str(att.get("pool_id") or "") != "work_codex":
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt pool_id {att.get('pool_id')} != work_codex",
            }
        if self.engine.require_attested_quota and att.get("client_entrypoint") != "codex_cli_exec":
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": "attempt was not admitted for the Codex CLI entrypoint",
            }
        if att.get("cancel_requested") or not (float(att.get("lease_expires_at") or 0) > self.engine._now()):
            return None, {"allowed": False, "code": "ATTEMPT_NOT_LAUNCHABLE",
                          "gate": "attempt_state", "reason": "cancelled or expired attempt"}
        status = str(att.get("status") or "").upper()
        if status not in _LAUNCHABLE_ATTEMPT_STATUSES:
            return None, {
                "allowed": False,
                "code": "ATTEMPT_NOT_LAUNCHABLE",
                "reason": f"attempt {clean_aid} is in non-launchable state {status}",
            }
        return att, None

    def check_quota_gate(
        self,
        *,
        task_id: str = "",
        attempt_id: str | None = None,
        dispatch_id: str = "",
        allow_v1_override_id: str | None = None,
        require_attempt: bool = False,
        requested_model: str | None = None,
        requested_effort: str | None = None,
    ) -> dict[str, Any]:
        pool = self.engine.get_pool_state("work_codex")
        att: dict[str, Any] | None = None
        if require_attempt or attempt_id is not None:
            att, att_err = self._validate_launchable_attempt(
                task_id=task_id,
                attempt_id=attempt_id or "",
                dispatch_id=dispatch_id,
            )
            if att_err is not None:
                return {**att_err, "v1_pool": pool}
            for key, requested in (("model_id", requested_model), ("effort", requested_effort)):
                if requested is not None and (not requested.strip() or
                        requested.strip().lower() != str(att.get(key) or "").strip().lower()):
                    return {"allowed": False, "code": "ATTEMPT_PARAMETER_MISMATCH",
                            "reason": f"{key} differs from admitted attempt; create a new handoff",
                            "v1_pool": pool}

        eff = pool.get("effective_availability", "UNKNOWN")
        if eff in ("COOLDOWN", "EXHAUSTED"):
            return {"allowed": False, "code": f"QUOTA_{eff}", "reason": f"work_codex pool is {eff}", "v1_pool": pool}

        if eff == "UNKNOWN":
            if self.engine.require_attested_quota:
                code = "QUOTA_EXPIRED" if pool.get("expired") else "QUOTA_UNKNOWN"
                return {"allowed": False, "code": code, "reason": "fresh verified Codex quota required",
                        "v1_pool": pool}
            if att is None:
                return {
                    "allowed": False,
                    "code": "ATTEMPT_NOT_LAUNCHABLE",
                    "reason": "cannot verify override without a valid launchable V1 attempt record",
                    "v1_pool": pool,
                }
            eff_ov_id = (allow_v1_override_id or att.get("override_id") or "").strip()
            if not eff_ov_id:
                code = "QUOTA_EXPIRED" if pool.get("expired") else "QUOTA_UNKNOWN"
                return {
                    "allowed": False,
                    "code": code,
                    "reason": f"work_codex pool is {code}; valid engine-verified audit override required",
                    "v1_pool": pool,
                }
            ok_ov, ov_reason = self._verify_engine_override(
                override_id=eff_ov_id,
                task_id=task_id or str(att["task_id"]),
                attempt_id=str(att["attempt_id"]),
                dispatch_id=dispatch_id or str(att["dispatch_id"]),
                attempt_row=att,
            )
            if not ok_ov:
                return {
                    "allowed": False,
                    "code": "OVERRIDE_INVALID",
                    "reason": ov_reason,
                    "v1_pool": pool,
                }

        max_slots = int(pool.get("effective_max_slots", pool.get("max_slots")) or 0)
        in_use = int(pool.get("in_use_slots") or 0)
        already_counted = bool(
            att is not None
            and att.get("pool_id") == "work_codex"
            and att.get("status") in ("QUEUED", "DISPATCHING", "RUNNING", "RECONCILING", "SUBMITTED")
        )
        other_slots = max(0, in_use - (1 if already_counted else 0))
        if max_slots <= 0 or other_slots >= max_slots:
            return {"allowed": False, "code": "SLOT_OCCUPIED", "reason": f"work_codex slots full ({in_use}/{max_slots})", "v1_pool": pool}
        return {"allowed": True, "code": "OK", "reason": "work_codex gate passed", "v1_pool": pool}

    def trigger_attempt(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        prompt: str,
        workspace_path: str = "",
        entrypoint: str = "codex_cli_exec",
        model_id: str = "gpt-6.2-sol",
        effort: str = "medium",
        resume_thread_id: str = "",
        bridge_port: int | None = None,
        bridge_token: str = "",
        override_id: str | None = None,
        allow_readonly_shell: bool = False,
        sandbox_mode: str = "read-only",
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Strictly validated, gate-checked, persistently deduplicated local Codex CLI execution."""
        if self._runner is None:
            raise EngineError(403, "EXECUTION_ADMISSION_REQUIRED",
                              "Codex 自动子进程缺少受控执行授权")
        req_caps: list[str] = ["active_wake", "select_model", "select_effort"]
        req_caps.append("resume_session" if resume_thread_id.strip() else "new_session")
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

        gate = self.check_quota_gate(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            allow_v1_override_id=override_id,
            require_attempt=True,
            requested_model=model_id,
            requested_effort=effort,
        )
        if not gate["allowed"]:
            return {
                "outcome": "GATE_BLOCKED",
                "dispatched": False,
                "entrypoint": entrypoint,
                "gate": gate,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
            }

        reserved, existing = self.store.reserve(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            entrypoint=entrypoint,
            requested_model=model_id,
            requested_effort=effort,
        )
        if not reserved:
            return {
                "outcome": "SUPPRESSED_DUPLICATE",
                "dispatched": False,
                "entrypoint": entrypoint,
                "existing_launch": existing,
            }

        if self.codex_exe is None:
            self.store.update(task_id=task_id, attempt_id=attempt_id, state="failed", detail="codex.exe not found")
            raise EngineError(503, "CLIENT_UNAVAILABLE", "本机未找到打包的 codex.exe 可执行文件")

        cmd = build_codex_exec_command(
            codex_exe=self.codex_exe,
            model_id=model_id,
            effort=effort,
            prompt=prompt,
            workspace_path=workspace_path,
            resume_thread_id=resume_thread_id,
            bridge_port=bridge_port,
            sandbox_mode=sandbox_mode,
            allow_readonly_shell=allow_readonly_shell,
        )
        env = {
            k: os.environ[k]
            for k in (
                "SystemRoot",
                "WINDIR",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "HOME",
                "PATH",
                "HOMEDRIVE",
                "HOMEPATH",
                "ProgramData",
            )
            if k in os.environ
        }
        if bridge_token:
            env[codex_wake.TOKEN_NAME] = bridge_token

        # A resumed thread can already have a matching model/effort from an older
        # turn. Only an appended turn_context is attributable to this invocation.
        prior_ref = ""
        if resume_thread_id.strip():
            prior_ref = extract_codex_param_evidence(
                sessions_dir=self.sessions_dir, thread_id=resume_thread_id.strip()
            )["evidence_ref"]

        # Recheck after dedup and command construction, before any client I/O.
        final_gate = self.check_quota_gate(
            task_id=task_id, attempt_id=attempt_id, dispatch_id=dispatch_id,
            allow_v1_override_id=override_id, require_attempt=True,
            requested_model=model_id, requested_effort=effort,
        )
        if not final_gate["allowed"]:
            self.store.update(task_id=task_id, attempt_id=attempt_id, state="failed",
                              detail="admission changed before launch")
            return {"outcome": "GATE_BLOCKED", "dispatched": False, "gate": final_gate,
                    "entrypoint": entrypoint, "task_id": task_id,
                    "attempt_id": attempt_id, "dispatch_id": dispatch_id}
        try:
            proc = self._runner(
                cmd,
                cwd=workspace_path or str(_PROJECT_ROOT),
                env=env,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            rec = self.store.update(task_id=task_id, attempt_id=attempt_id, state="uncertain", detail=str(exc))
            return {"outcome": "UNCERTAIN", "dispatched": True, "entrypoint": entrypoint, "launch": rec}

        observed_thread_id, final_agent_message, has_turn_receipt = _codex_turn_receipt(
            proc.stdout or "", resume_thread_id.strip()
        )
        completed = proc.returncode == 0 and has_turn_receipt
        if not completed:
            final_agent_message = ""
        final_state = "completed" if completed else "uncertain"
        rec = self.store.update(
            task_id=task_id,
            attempt_id=attempt_id,
            state=final_state,
            thread_id=observed_thread_id,
            exit_code=proc.returncode,
            detail=(proc.stderr or "").strip()[:300],
        )

        ev = extract_codex_param_evidence(sessions_dir=self.sessions_dir, thread_id=observed_thread_id if completed else "")
        if prior_ref and prior_ref == ev["evidence_ref"]:
            ev = {**ev, "evidence_found": False, "observed_model": "UNKNOWN",
                  "observed_effort": "UNKNOWN", "evidence_ref": ""}
        param_res = self.engine.record_attempt_param_evidence(
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            observed_model=ev["observed_model"] if ev["evidence_found"] else None,
            observed_effort=ev["observed_effort"] if ev["evidence_found"] else None,
            observed_provider=ev["observed_provider"],
            evidence_ref=ev["evidence_ref"],
            source="codex_cli_adapter",
        )
        # Platform-controlled runner issues a scoped credential (never exposed to codex.exe child)
        # and records stop confirmation ONLY after observing managed subprocess exit (rc=0)
        stop_conf: dict[str, Any] | None = None
        if proc.returncode == 0:
            stop_cred = self.engine.issue_runner_stop_credential(
                adapter_id="codex_cli_adapter",
                task_id=task_id,
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
            )
            stop_conf = self.engine.record_attempt_stop_confirmation(
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                client_state="STOPPED",
                evidence_ref=f"codex-exit://{observed_thread_id or attempt_id}#rc={proc.returncode}",
                adapter_token=stop_cred["adapter_token"],
            )
        return {
            "outcome": "COMPLETED" if completed else "UNCERTAIN",
            "dispatched": True,
            "entrypoint": entrypoint,
            "thread_id": observed_thread_id,
            "exit_code": proc.returncode,
            "final_message": final_agent_message[:_FINAL_MESSAGE_LIMIT],
            "final_message_truncated": len(final_agent_message) > _FINAL_MESSAGE_LIMIT,
            "launch": rec,
            "param_evidence": ev,
            "param_verification": param_res["param_verification"],
            "stop_confirmation": stop_conf,
        }

    def reconcile_after_restart(self) -> list[dict[str, Any]]:
        """Reconcile interrupted local Codex CLI launches against V1ControlEngine (never auto-relaunch!)."""
        out: list[dict[str, Any]] = []
        for rec in self.store.list_incomplete():
            tid = rec["task_id"]
            aid = rec["attempt_id"]
            try:
                att = self.engine.get_attempt(aid)
            except EngineError:
                updated = self.store.update(task_id=tid, attempt_id=aid, state="orphaned", detail="attempt missing in V1 DB")
                out.append({"launch": updated, "action": "marked_orphaned", "relaunched": False})
                continue
            if att["status"] in ("SUBMITTED", "VERIFIED", "FAILED", "CANCELLED"):
                updated = self.store.update(
                    task_id=tid,
                    attempt_id=aid,
                    state=f"reconciled_{att['status'].lower()}",
                    detail=f"platform attempt already {att['status']}; duplicate launch suppressed",
                )
                out.append({"launch": updated, "attempt_status": att["status"], "action": "reconciled_from_platform", "relaunched": False})
            else:
                with self.engine._tx() as conn:
                    conn.execute(
                        "UPDATE attempts SET status='RECONCILING', updated_at=? WHERE attempt_id=? AND status IN ('QUEUED', 'DISPATCHING', 'RUNNING')",
                        (_utc_now_iso(), aid),
                    )
                updated = self.store.update(
                    task_id=tid,
                    attempt_id=aid,
                    state="reconciling_held",
                    detail="moved to RECONCILING on restart; single-writer lease preserved, relaunch suppressed",
                )
                out.append({"launch": updated, "attempt_status": "RECONCILING", "action": "held_reconciling", "relaunched": False})
        return out
