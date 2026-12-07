"""Real Antigravity 8766 + Neon ClientAdapter (S1-02).

Stage-1 scope:
- Exclusively enables `gemini-neon` via Antigravity `agentapi` (rejects all other models).
- Establishes L2+ session binding using live `agentapi get-conversation-metadata` plus a
  short-lived platform-issued session token (honestly recording unverifiable model/effort as None).
- Implements frozen ClientAdapter operations: `dispatch`, `status`, `cancel`, and `receive_report`
  with full `dispatch_id` & `report_id` idempotency backed directly by V1ControlEngine.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time
from typing import Any, Protocol
from urllib.parse import urlsplit

from .engine import EngineError, V1ControlEngine

_SAFE_CONV_ID = re.compile(r"^[A-Za-z0-9._-]{3,128}$")
_DISPATCH_ID_MARKER_RE = re.compile(r"dispatch_id=([A-Za-z0-9._-]+)")


def _default_agy_brain_dir() -> Path:
    env = os.environ.get("MEOW_AGY_BRAIN_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "antigravity" / "brain"


def parse_observed_antigravity_model(raw_model: str | None) -> tuple[str | None, str | None]:
    """Parse an observed Antigravity model string into `(canonical_family, observed_effort)`.

    Examples:
      - `gemini-4-neon-high` -> `('gemini-neon', 'high')`
      - `gemini-4-hydrogen-medium` -> `('gemini-hydrogen', 'medium')`
      - `gemini-4-hydrogen-tiered-high` -> `('gemini-hydrogen', 'tiered-high')`
      - `claude-sonnet-5-5-medium` -> `('claude-sonnet-5.5', 'medium')`
    """
    raw = (raw_model or "").strip().lower()
    if not raw:
        return None, None
    prefixes = (
        ("gemini-4-neon-", "gemini-neon"),
        ("gemini-neon-", "gemini-neon"),
        ("gemini-4-hydrogen-", "gemini-hydrogen"),
        ("gemini-hydrogen-", "gemini-hydrogen"),
        ("gemini-4-carbon-", "gemini-carbon"),
        ("claude-sonnet-5-5-", "claude-sonnet-5.5"),
        ("claude-sonnet-5.5-", "claude-sonnet-5.5"),
        ("claude-opus-5-5-", "claude-opus-5.5"),
        ("claude-opus-5.5-", "claude-opus-5.5"),
    )
    for pref, family in prefixes:
        if raw.startswith(pref):
            eff = raw[len(pref) :].strip() or None
            return family, eff
    exact = {
        "gemini-neon": "gemini-neon",
        "gemini-4-neon": "gemini-neon",
        "gemini-hydrogen": "gemini-hydrogen",
        "gemini-4-hydrogen": "gemini-hydrogen",
        "claude-sonnet-5.5": "claude-sonnet-5.5",
        "claude-opus-5.5": "claude-opus-5.5",
    }
    if raw in exact:
        return exact[raw], None
    return None, None


def inspect_dispatch_execution_model(
    *,
    brain_dir: Path,
    conversation_id: str,
    dispatch_id: str,
    attempt_created_at: str | None = None,
) -> dict[str, Any]:
    """Inspect ONLY the execution record for `dispatch_id` in `transcript.jsonl` (zero raw thinking)."""
    cid = (conversation_id or "").strip()
    if not _SAFE_CONV_ID.fullmatch(cid) or cid in (".", "..") or not brain_dir.is_dir():
        return {"evidence_found": False, "observed_models": [], "observed_families": [], "observed_efforts": []}
    root = brain_dir.resolve()
    tpath = (root / cid / ".system_generated" / "logs" / "transcript.jsonl").resolve()
    if root not in tpath.parents or not tpath.is_file():
        return {"evidence_found": False, "observed_models": [], "observed_families": [], "observed_efforts": []}

    try:
        raw_lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"evidence_found": False, "observed_models": [], "observed_families": [], "observed_efforts": []}

    records: list[dict[str, Any]] = []
    for ln in raw_lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)

    # Locate the exact USER_INPUT / SYSTEM_MESSAGE step containing `dispatch_id=<dispatch_id>`
    # (`agentapi send-message` without `--as-user` logs dispatch prompts as `SYSTEM_MESSAGE`).
    target_marker = f"dispatch_id={dispatch_id}"
    start_idx = -1
    for i, rec in enumerate(records):
        if rec.get("type") in ("USER_INPUT", "SYSTEM_MESSAGE") and target_marker in str(rec.get("content") or ""):
            start_idx = i

    scoped_models: list[str] = []
    if start_idx >= 0:
        for rec in records[start_idx + 1 :]:
            if rec.get("type") in ("USER_INPUT", "SYSTEM_MESSAGE"):
                m = _DISPATCH_ID_MARKER_RE.search(str(rec.get("content") or ""))
                if m and m.group(1) != dispatch_id:
                    break
            mod = rec.get("model")
            if isinstance(mod, str) and mod.strip():
                scoped_models.append(mod.strip())
    elif attempt_created_at:
        for rec in records:
            ts = str(rec.get("created_at") or "")
            if ts and ts >= attempt_created_at:
                mod = rec.get("model")
                if isinstance(mod, str) and mod.strip():
                    scoped_models.append(mod.strip())

    if not scoped_models:
        return {"evidence_found": False, "observed_models": [], "observed_families": [], "observed_efforts": []}

    unique_models: list[str] = []
    families: list[str] = []
    efforts: list[str] = []
    for mod in scoped_models:
        if mod not in unique_models:
            unique_models.append(mod)
        fam, eff = parse_observed_antigravity_model(mod)
        if fam and fam not in families:
            families.append(fam)
        if eff and eff not in efforts:
            efforts.append(eff)

    return {
        "evidence_found": True,
        "scope_matched_by": "dispatch_id_marker" if start_idx >= 0 else "attempt_created_at",
        "step_count": len(scoped_models),
        "observed_models": unique_models,
        "observed_families": families,
        "observed_efforts": efforts,
        "primary_model": unique_models[-1],
        "primary_family": families[-1] if families else None,
        "primary_effort": efforts[-1] if efforts else None,
    }


class AgentApiProtocol(Protocol):
    def get_conversation_metadata(self, conversation_id: str) -> dict[str, Any]: ...

    def send_message(
        self,
        conversation_id: str,
        content: str,
        *,
        title: str = "MeowAI Neon Task",
        as_user: bool = False,
    ) -> dict[str, Any]: ...


class RealAgentApiClient:
    """Subprocess wrapper over the local Antigravity `agentapi` CLI (never mocks)."""

    def __init__(self, binary: str | None = None, *, timeout_seconds: float = 30.0) -> None:
        self.binary = binary
        self.timeout_seconds = float(timeout_seconds)

    def _resolve_bin(self) -> str:
        resolved = self.binary or shutil.which("agentapi")
        if not resolved:
            raise EngineError(503, "UNAVAILABLE", "agentapi CLI not found in PATH")
        return resolved

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        binary = self._resolve_bin()
        try:
            proc = subprocess.run(
                [binary, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                shell=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise EngineError(504, "TIMEOUT", f"agentapi timed out after {self.timeout_seconds}s") from exc
        except OSError as exc:
            raise EngineError(503, "UNAVAILABLE", f"failed to invoke agentapi: {exc}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise EngineError(503, "UNAVAILABLE", f"agentapi exited {proc.returncode}: {err}")
        return proc

    def get_conversation_metadata(self, conversation_id: str) -> dict[str, Any]:
        proc = self._run("get-conversation-metadata", conversation_id)
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise EngineError(502, "UNAVAILABLE", "agentapi returned invalid JSON metadata") from exc
        meta = (
            data.get("response", {})
            .get("conversationMetadata", {})
            .get("metadata")
        )
        if not isinstance(meta, dict):
            raise EngineError(502, "UNAVAILABLE", "agentapi metadata missing conversationMetadata.metadata")
        return meta

    def send_message(
        self,
        conversation_id: str,
        content: str,
        *,
        title: str = "MeowAI Neon Task",
        as_user: bool = False,
    ) -> dict[str, Any]:
        binary = self._resolve_bin()
        safe_content = content
        # Windows .bat/.cmd shims truncate argv strings at embedded newlines via cmd.exe (%*).
        if binary.lower().endswith((".bat", ".cmd")):
            safe_content = " | ".join(line.strip() for line in content.splitlines() if line.strip())
        args = ["send-message"]
        if as_user:
            args.append("--as-user")
        elif title:
            args.append(f"--title={title}")
        args.extend([conversation_id, safe_content])
        proc = self._run(*args)
        return {"ok": True, "stdout": (proc.stdout or "").strip()}


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_neon_dispatch_prompt(
    *,
    task_id: str,
    attempt_id: str,
    dispatch_id: str,
    objective: str,
    workspace_ref: str,
    base_sha: str,
    session_id: str,
    report_url: str,
    session_token_file: str = "",
) -> str:
    tok_part = f"session_token_file={session_token_file}\n" if session_token_file else ""
    return (
        f"[MeowAI V1 Real Dispatch]\n"
        f"task_id={task_id}\n"
        f"attempt_id={attempt_id}\n"
        f"dispatch_id={dispatch_id}\n"
        f"session_id={session_id}\n"
        f"workspace={workspace_ref}\n"
        f"base_sha={base_sha}\n"
        f"report_url={report_url}\n"
        f"{tok_part}"
        f"objective={objective}\n"
        f"Instructions: Work strictly inside workspace, run offline tests, git commit your change, "
        f"read X-Session-Token from session_token_file (never print it), and POST JSON "
        f"{{task_id, attempt_id, dispatch_id, report_id, session_id, event_type:'SUBMITTED', commit_sha}} "
        f"with headers Origin: http://127.0.0.1:8766 and X-Session-Token to report_url."
    )


def build_hydrogen_qa_prompt(
    *,
    task_id: str,
    attempt_id: str,
    dispatch_id: str,
    objective: str,
    workspace_ref: str,
    base_sha: str,
    target_commit_sha: str,
    session_id: str,
    report_url: str,
    session_token_file: str = "",
) -> str:
    tok_part = f"session_token_file={session_token_file}\n" if session_token_file else ""
    parsed_url = urlsplit(report_url)
    origin_hdr = f"{parsed_url.scheme}://{parsed_url.netloc}" if parsed_url.scheme and parsed_url.netloc else "http://127.0.0.1:8766"
    return (
        f"[MeowAI V1 Independent Read-Only QA Dispatch]\n"
        f"reviewer=gemini-hydrogen\n"
        f"mode=qa_readonly\n"
        f"task_id={task_id}\n"
        f"attempt_id={attempt_id}\n"
        f"dispatch_id={dispatch_id}\n"
        f"session_id={session_id}\n"
        f"workspace={workspace_ref}\n"
        f"base_sha={base_sha}\n"
        f"target_commit_sha={target_commit_sha}\n"
        f"report_url={report_url}\n"
        f"{tok_part}"
        f"objective={objective}\n"
        f"Instructions: Perform STRICTLY READ-ONLY QA review of target_commit_sha inside workspace "
        f"(DO NOT modify files and DO NOT git commit). Inspect git show --stat target_commit_sha, "
        f"verify acceptance criteria and offline tests, read X-Session-Token from session_token_file "
        f"(never print it), and POST JSON "
        f"{{task_id, attempt_id, dispatch_id, report_id, session_id, event_type:'QA_PASSED' or 'QA_FAILED', "
        f"commit_sha:'{target_commit_sha}', payload:{{verdict:'PASSED'|'FAILED', checked_sha:'{target_commit_sha}', "
        f"summary:'...', findings:[...]}}}} with headers Origin: {origin_hdr} and X-Session-Token to report_url."
    )


@dataclass
class _DispatchRecord:
    req_hash: str
    response: dict[str, Any]


class NeonBridgeAdapter:
    """Antigravity 8766 Bridge ClientAdapter supporting Neon (dev) and Hydrogen (dedicated QA) with L2+ binding."""

    adapter_id = "antigravity-8766"
    allowed_models = frozenset({"gemini-neon", "neon", "gemini-hydrogen", "hydrogen"})
    qa_models = frozenset({"gemini-hydrogen"})

    def __init__(
        self,
        engine: V1ControlEngine,
        *,
        agentapi: AgentApiProtocol | None = None,
        clock=None,
        brain_dir: Path | str | None = None,
    ) -> None:
        self.engine = engine
        self.agentapi: AgentApiProtocol = agentapi or RealAgentApiClient()
        self._clock = clock or time.time
        self.brain_dir = Path(brain_dir) if brain_dir is not None else _default_agy_brain_dir()
        self._dispatches: dict[str, _DispatchRecord] = {}

    def _resolve_antigravity_model(self, model: str) -> str:
        cleaned = (model or "").strip().lower()
        if cleaned in ("gemini-neon", "neon"):
            return "gemini-neon"
        if cleaned in ("gemini-hydrogen", "hydrogen"):
            return "gemini-hydrogen"
        raise EngineError(
            403,
            "UNSUPPORTED",
            f"8766 bridge only supports gemini-neon and gemini-hydrogen, rejected {model!r}",
        )

    def bind_session(
        self,
        *,
        conversation_id: str,
        requested_model: str = "gemini-neon",
        requested_effort: str = "high",
        provider_account_ref: str = "google-ai-pro",
        ttl_seconds: float = 900.0,
    ) -> dict[str, Any]:
        canonical_model = self._resolve_antigravity_model(requested_model)
        conv_id = conversation_id.strip()
        if not conv_id:
            raise EngineError(422, "INVALID_REQUEST", "conversation_id is required")

        meta = self.agentapi.get_conversation_metadata(conv_id)
        root_id = str(meta.get("rootConversationId") or conv_id)
        if not root_id:
            raise EngineError(502, "UNAVAILABLE", "Antigravity metadata lacked rootConversationId")

        # Only populate verified_model / verified_effort if trusted metadata explicitly exposes them.
        # L2 strictly proves session binding; reject immediately if trusted metadata contradicts requested model family.
        observed_model = meta.get("verifiedModel")
        observed_effort = meta.get("verifiedEffort")
        planner_cfg = (
            (meta.get("staticConfig") or {})
            .get("cascadeConfig", {})
            .get("plannerConfig", {})
            if isinstance(meta.get("staticConfig"), dict)
            else {}
        )
        trusted_meta_model = (
            observed_model
            if (isinstance(observed_model, str) and observed_model.strip())
            else planner_cfg.get("modelName")
            if isinstance(planner_cfg, dict) and isinstance(planner_cfg.get("modelName"), str) and planner_cfg.get("modelName").strip()
            else planner_cfg.get("requestedModel")
            if isinstance(planner_cfg, dict) and isinstance(planner_cfg.get("requestedModel"), str) and planner_cfg.get("requestedModel").strip()
            else None
        )
        if isinstance(trusted_meta_model, str) and trusted_meta_model.strip():
            meta_family, meta_effort = parse_observed_antigravity_model(trusted_meta_model)
            if meta_family is not None and meta_family != canonical_model:
                self.engine._audit_rejection(
                    code="SESSION_MISMATCH",
                    detail=f"trusted metadata model {trusted_meta_model} (family={meta_family}) != requested {canonical_model}",
                    source=self.adapter_id,
                )
                raise EngineError(
                    403,
                    "SESSION_MISMATCH",
                    f"会话可信模型元数据 {trusted_meta_model} 与请求模型 {canonical_model} 不一致，拒绝绑定",
                )
            verified_model: str | None = meta_family if (isinstance(observed_model, str) and observed_model.strip() and meta_family) else (
                observed_model.strip().lower() if isinstance(observed_model, str) and observed_model.strip() else None
            )
            verified_effort: str | None = (
                observed_effort.strip().lower()
                if isinstance(observed_effort, str) and observed_effort.strip()
                else meta_effort if (isinstance(observed_model, str) and observed_model.strip() and meta_effort) else None
            )
        else:
            verified_model = None
            verified_effort = None

        plan_model_hint = str(planner_cfg.get("planModel") or "") if isinstance(planner_cfg, dict) else ""
        trust_level = "L3" if (verified_model is not None and verified_effort is not None) else "L2"
        basis = (
            f"agentapi:get-conversation-metadata(root={root_id},"
            f"mode={meta.get('interactionMode', 'unknown')}"
            f"{',plan=' + plan_model_hint if plan_model_hint else ''})+short_lived_session_token"
        )
        token = secrets.token_urlsafe(32)
        session = self.engine.bind_session(
            adapter_id=self.adapter_id,
            provider_account_ref=provider_account_ref,
            external_session_ref=conv_id,
            trust_level=trust_level,
            requested_model=canonical_model,
            requested_effort=requested_effort,
            verified_model=verified_model,
            verified_effort=verified_effort,
            verification_basis=basis,
            session_token=token,
            token_ttl_seconds=ttl_seconds,
        )
        return {
            "session_id": session["session_id"],
            "session_token": token,
            "token_expires_at": session["token_expires_at"],
            "external_session_ref": session["external_session_ref"],
            "trust_level": session["trust_level"],
            "requested_model": session["requested_model"],
            "requested_effort": session["requested_effort"],
            "verified_model": session["verified_model"],
            "verified_effort": session["verified_effort"],
            "verification_basis": session["verification_basis"],
        }

    def verify_session_token(self, session_id: str, session_token: str) -> dict[str, Any]:
        if not session_id or not session_token:
            raise EngineError(401, "AUTH_FAILED", "session_id and session_token are required")
        session = self.engine.get_session(session_id)
        if session["status"] != "ACTIVE":
            raise EngineError(403, "SESSION_MISMATCH", f"session status is {session['status']}, not ACTIVE")
        exp = session.get("token_expires_at")
        if exp is None or float(exp) <= float(self._clock()):
            raise EngineError(401, "AUTH_FAILED", "session token expired")
        expected_hash = session.get("session_token_hash") or ""
        supplied_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
        if not expected_hash or not secrets.compare_digest(expected_hash, supplied_hash):
            raise EngineError(401, "AUTH_FAILED", "invalid session token")
        return session

    def dispatch(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        objective: str,
        workspace_ref: str,
        base_sha: str,
        model: str,
        effort: str,
        session_id: str,
        session_token: str,
        report_url: str = "http://127.0.0.1:8766/api/v1/bridge/report",
        session_token_file: str = "",
        dispatch_mode: str = "dev",
        target_commit_sha: str = "",
    ) -> dict[str, Any]:
        canonical_model = self._resolve_antigravity_model(model)
        mode = (dispatch_mode or "dev").strip().lower()
        if mode not in ("dev", "qa_readonly"):
            raise EngineError(422, "INVALID_REQUEST", f"unsupported dispatch_mode: {dispatch_mode!r}")
        if mode == "qa_readonly" and canonical_model not in self.qa_models:
            raise EngineError(
                403,
                "QA_ROUTE_ONLY",
                f"dedicated QA route requires gemini-hydrogen (never falls back to {canonical_model})",
            )
        session = self.verify_session_token(session_id, session_token)
        if session["trust_level"] not in ("L2", "L3"):
            raise EngineError(403, "SESSION_MISMATCH", "8766 bridge requires L2+ session binding")
        if str(session.get("requested_model") or "").strip().lower() != canonical_model:
            raise EngineError(
                403,
                "SESSION_MISMATCH",
                f"session is bound to {session.get('requested_model')}, cannot dispatch {canonical_model}",
            )

        req_hash = _canonical_hash(
            {
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "objective": objective,
                "workspace_ref": workspace_ref,
                "base_sha": base_sha,
                "target_commit_sha": target_commit_sha,
                "dispatch_mode": mode,
                "model": canonical_model,
                "effort": effort,
                "session_id": session_id,
            }
        )
        prior = self._dispatches.get(dispatch_id)
        if prior is not None:
            if prior.req_hash == req_hash:
                return {**prior.response, "status": "ALREADY_ACCEPTED"}
            raise EngineError(409, "IDEMPOTENCY_CONFLICT", "dispatch_id reused with different payload on bridge")

        # Verify attempt exists and attach session in V1ControlEngine
        att = self.engine.get_attempt(attempt_id)
        if att["task_id"] != task_id or att["dispatch_id"] != dispatch_id:
            raise EngineError(409, "INVALID_REQUEST", "attempt does not match task_id/dispatch_id")
        self.engine.attach_attempt_session(
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            session_id=session_id,
            source=self.adapter_id,
        )

        # Wake real bound Antigravity conversation (never includes raw session_token in wake logs)
        if mode == "qa_readonly":
            prompt = build_hydrogen_qa_prompt(
                task_id=task_id,
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                objective=objective,
                workspace_ref=workspace_ref,
                base_sha=base_sha,
                target_commit_sha=target_commit_sha or base_sha,
                session_id=session_id,
                report_url=report_url,
                session_token_file=session_token_file,
            )
            title = f"MeowAI QA {task_id[:8]}"
        else:
            prompt = build_neon_dispatch_prompt(
                task_id=task_id,
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                objective=objective,
                workspace_ref=workspace_ref,
                base_sha=base_sha,
                session_id=session_id,
                report_url=report_url,
                session_token_file=session_token_file,
            )
            title = f"MeowAI Task {task_id[:8]}"
        self.agentapi.send_message(
            session["external_session_ref"],
            prompt,
            title=title,
            as_user=False,
        )

        response = {
            "status": "ACCEPTED",
            "dispatch_mode": mode,
            "model": canonical_model,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "dispatch_id": dispatch_id,
            "session_id": session_id,
            "external_session_ref": session["external_session_ref"],
            "trust_level": session["trust_level"],
            "verified_model": session.get("verified_model"),
            "verified_effort": session.get("verified_effort"),
            "verification_basis": session["verification_basis"],
        }
        self._dispatches[dispatch_id] = _DispatchRecord(req_hash=req_hash, response=response)
        return response

    def status(self, *, dispatch_id: str, task_id: str | None = None, attempt_id: str | None = None) -> dict[str, Any]:
        with self.engine._lock:
            row = self.engine._conn.execute(
                "SELECT * FROM attempts WHERE dispatch_id=?",
                (dispatch_id,),
            ).fetchone()
        if row is None:
            return {
                "status": "UNKNOWN",
                "dispatch_id": dispatch_id,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "last_report_id": None,
                "last_report": None,
            }
        att = self.engine._attempt_dict(row)
        if (task_id and att["task_id"] != task_id) or (attempt_id and att["attempt_id"] != attempt_id):
            raise EngineError(409, "INVALID_REQUEST", "dispatch_id does not match task_id/attempt_id")

        with self.engine._lock:
            rep = self.engine._conn.execute(
                """
                SELECT report_id, event_type, payload_summary, evidence_ref, created_at
                FROM events
                WHERE dispatch_id=? AND report_id IS NOT NULL
                ORDER BY seq DESC LIMIT 1
                """,
                (dispatch_id,),
            ).fetchone()

        mapped = att["status"]
        if mapped in ("QUEUED", "DISPATCHING", "RECONCILING"):
            mapped = "RUNNING" if att["status"] in ("QUEUED", "DISPATCHING") else "UNKNOWN"
        elif mapped == "VERIFIED":
            mapped = "SUBMITTED"

        last_report = None
        last_report_id = None
        if rep is not None:
            last_report_id = rep["report_id"]
            last_report = {
                "report_id": rep["report_id"],
                "event_type": rep["event_type"],
                "payload": json.loads(rep["payload_summary"]),
                "evidence_ref": rep["evidence_ref"],
                "created_at": rep["created_at"],
            }

        return {
            "status": mapped,
            "engine_attempt_status": att["status"],
            "task_id": att["task_id"],
            "attempt_id": att["attempt_id"],
            "dispatch_id": att["dispatch_id"],
            "session_id": att["session_id"],
            "cancel_requested": att["cancel_requested"],
            "commit_sha": att["commit_sha"],
            "last_report_id": last_report_id,
            "last_report": last_report,
        }

    def cancel(
        self,
        *,
        actor: str,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        reason: str,
        confirm: bool = False,
    ) -> dict[str, Any]:
        req = self.engine.request_cancel(
            actor=actor,
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            reason=reason,
        )
        if not confirm:
            return {
                "status": "CANCEL_REQUESTED",
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "attempt": req["attempt"],
            }

        # Confirmed cancellation transitions attempt to CANCELLED and releases slot.
        att = req["attempt"]
        if att["status"] == "RECONCILING":
            updated = self.engine.resolve_reconciliation(
                attempt_id=attempt_id,
                dispatch_id=dispatch_id,
                observed_status="CANCELLED",
                reason=reason,
                source=self.adapter_id,
            )
            return {
                "status": "CANCELLED",
                "task_id": task_id,
                "attempt_id": attempt_id,
                "dispatch_id": dispatch_id,
                "attempt": updated,
            }
        rec = self.engine.receive_client_report(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            report_id=f"cancel-confirm-{dispatch_id}",
            event_type="CANCELLED",
            payload={"reason": reason},
            session_id=att.get("session_id"),
            source=self.adapter_id,
        )
        return {
            "status": "CANCELLED",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "dispatch_id": dispatch_id,
            "attempt": rec["attempt"],
        }

    def receive_report(
        self,
        *,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        report_id: str,
        session_id: str,
        session_token: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        commit_sha: str | None = None,
        evidence_ref: str | None = None,
    ) -> dict[str, Any]:
        session = self.verify_session_token(session_id, session_token)
        att = self.engine.get_attempt(attempt_id)
        ev_upper = str(event_type or "").strip().upper()

        # Verify actual executed model family & effort strictly from THIS dispatch_id's execution record.
        obs = inspect_dispatch_execution_model(
            brain_dir=self.brain_dir,
            conversation_id=str(session.get("external_session_ref") or ""),
            dispatch_id=dispatch_id,
            attempt_created_at=att.get("created_at"),
        )
        expected_family = str(att.get("model_id") or "").strip().lower()
        requested_effort = str(att.get("effort") or "").strip().lower()
        model_verification: dict[str, Any] = {
            "evidence_found": bool(obs.get("evidence_found")),
            "expected_family": expected_family,
            "requested_effort": requested_effort,
            "session_trust_level": session.get("trust_level"),
        }
        if obs.get("evidence_found"):
            observed_families = list(obs.get("observed_families") or [])
            observed_efforts = list(obs.get("observed_efforts") or [])
            observed_models = list(obs.get("observed_models") or [])
            family_matched = bool(observed_models) and all(
                parse_observed_antigravity_model(m)[0] == expected_family for m in observed_models
            )
            effort_deviation = bool(observed_efforts) and any(e != requested_effort for e in observed_efforts)
            model_verification.update(
                {
                    "scope_matched_by": obs.get("scope_matched_by"),
                    "step_count": obs.get("step_count", 0),
                    "observed_models": observed_models,
                    "observed_families": observed_families,
                    "observed_efforts": observed_efforts,
                    "observed_model": obs.get("primary_model"),
                    "observed_family": obs.get("primary_family"),
                    "observed_effort": obs.get("primary_effort"),
                    "family_matched": family_matched,
                    "effort_deviation": effort_deviation,
                }
            )
            # Model family mismatch on QA report CANNOT count as independent QA!
            if ev_upper in ("QA_PASSED", "QA_FAILED") and not family_matched:
                detail = (
                    f"dispatch {dispatch_id} observed model family {observed_families} ({observed_models}) "
                    f"does not match expected QA reviewer {expected_family}; cannot count as independent QA"
                )
                self.engine._audit_rejection(
                    code="QA_MODEL_FAMILY_MISMATCH",
                    detail=detail,
                    source=self.adapter_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    session_id=session_id,
                    dispatch_id=dispatch_id,
                )
                raise EngineError(409, "QA_MODEL_FAMILY_MISMATCH", detail)

        enriched_payload = dict(payload) if isinstance(payload, dict) else {}
        if obs.get("evidence_found"):
            enriched_payload["model_verification"] = model_verification

        res = self.engine.receive_client_report(
            task_id=task_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            report_id=report_id,
            event_type=event_type,
            payload=enriched_payload,
            commit_sha=commit_sha,
            evidence_ref=evidence_ref,
            session_id=session_id,
            source=self.adapter_id,
        )
        out: dict[str, Any] = {"status": res["outcome"], "attempt": res["attempt"]}
        if obs.get("evidence_found"):
            out["model_verification"] = model_verification
        return out
