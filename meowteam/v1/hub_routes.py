"""Starlette route bindings exposing V1ControlEngine on the existing 8770 hub."""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from typing import Any, Callable

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from ..protocol import LongText, ShortText, StrictModel
from ..quota_center import update_signed_pool_observation
from ..server import Problem, integer, payload
from .engine import ACTIVE_ATTEMPT_STATUSES, DispatchIntent, EngineError, V1ControlEngine
from .scheduler import PipelineScheduler
from .worktree import WorktreeError
from . import mcp_readonly, team_plan
from .quota_collector import (
    DEEPSEEK_API_KEY_ENV,
    DEEPSEEK_BALANCE_URL,
    DEEPSEEK_COLLECTOR_SOURCE,
    DEEPSEEK_EXPECTED_CLIENT_APP,
    DEEPSEEK_EXPECTED_PROVIDER,
    DEEPSEEK_POOL_ID,
    collect_and_write_deepseek_observation,
    _wallet_tag,
    wallet_query_status,
    fetch_deepseek_balance_http,
)


def parse_codex_qa_verdict(final_message: str, expected_sha: str) -> dict[str, Any]:
    """Read a single terminal, fenced JSON verdict from the runner's final message."""
    opening = re.findall(r"(?m)^[ \t]*`{3}json[ \t]*\r?$", final_message)
    block = re.search(r"(?ms)^`{3}json[ \t]*\r?\n(.*?)\r?\n`{3}[ \t]*\Z", final_message.rstrip())
    if len(opening) != 1 or block is None:
        raise ValueError("QA requires one terminal fenced JSON verdict")

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("QA verdict contains duplicate JSON fields")
            result[key] = value
        return result

    verdict = json.loads(block.group(1), object_pairs_hook=unique_fields)
    if not isinstance(verdict, dict) or verdict.keys() != {"verdict", "checked_sha", "findings"}:
        raise ValueError("QA verdict must contain verdict, checked_sha and findings")
    if verdict["verdict"] not in ("PASS", "FAIL"):
        raise ValueError("QA verdict must be PASS or FAIL")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_sha) or verdict["checked_sha"] != expected_sha:
        raise ValueError("QA verdict SHA does not match the target")
    findings = verdict["findings"]
    if (not isinstance(findings, list)
            or any(not isinstance(item, str) or not item.strip() for item in findings)
            or (verdict["verdict"] == "FAIL" and not findings)):
        raise ValueError("QA findings must be nonblank strings, with at least one finding for FAIL")
    return verdict


class V1TaskCreateInput(StrictModel):
    task_kind: str = Field(default="", max_length=40)
    objective: ShortText
    context: LongText | None = None
    acceptance_criteria: list[ShortText] = Field(
        default_factory=lambda: ["完成任务并通过确定性验证"],
        min_length=1,
        max_length=12,
    )
    repo_ref: str = Field(default="", max_length=500)
    base_sha: str = Field(default="", max_length=64)
    verify_cmd_id: str = Field(default="", max_length=128)
    lane: str = Field(default="L1_STANDARD", max_length=32)
    preapproved_reviewer_model: str = Field(default="", max_length=64)
    preapproved_reviewer_effort: str = Field(default="", max_length=32)
    max_auto_reworks: int | None = Field(default=None, ge=0, le=1)
    in_scope_paths: list[ShortText] = Field(default_factory=list, max_length=64)
    out_of_scope_paths: list[ShortText] = Field(default_factory=list, max_length=64)


class V1TaskPatchInput(StrictModel):
    objective: ShortText | None = None
    context: str | None = Field(default=None, max_length=12000)
    repo_ref: str | None = Field(default=None, max_length=500)
    acceptance_criteria: list[ShortText] | None = Field(default=None, min_length=1, max_length=12)


class V1DispatchInput(StrictModel):
    selection: team_plan.Selection | None = None
    task_id: str = Field(min_length=1, max_length=64)
    model: str = Field(default="gemini-neon", min_length=1, max_length=64)
    effort: str | None = Field(default=None, max_length=32)
    workspace_path: str | None = Field(default=None, max_length=500)
    lease_seconds: float = Field(default=300.0, gt=0, le=86400)
    override_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=64)
    conversation_id: str | None = Field(default=None, max_length=128)
    session_token: str | None = Field(default=None, max_length=256)
    client_entrypoint: str = Field(default="", max_length=64)


class V1QaDispatchInput(StrictModel):
    selection: team_plan.Selection | None = None
    task_id: str = Field(min_length=1, max_length=64)
    target_commit_sha: str | None = Field(default=None, max_length=64)
    model: str = Field(default="gemini-hydrogen", min_length=1, max_length=64)
    effort: str | None = Field(default=None, max_length=32)
    workspace_path: str | None = Field(default=None, max_length=500)
    lease_seconds: float = Field(default=300.0, gt=0, le=86400)
    override_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=64)
    conversation_id: str | None = Field(default=None, max_length=128)
    session_token: str | None = Field(default=None, max_length=256)
    client_entrypoint: str = Field(default="", max_length=64)


class V1ClientReportInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    attempt_id: str = Field(min_length=1, max_length=64)
    dispatch_id: str = Field(min_length=1, max_length=128)
    report_id: str = Field(min_length=1, max_length=128)
    event_type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    commit_sha: str | None = Field(default=None, max_length=64)
    evidence_ref: str | None = Field(default=None, max_length=500)
    session_id: str | None = Field(default=None, max_length=64)


class V1OverrideInput(StrictModel):
    reason: ShortText
    account_ref: ShortText
    pool_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    ttl_seconds: float = Field(default=300.0, gt=0, le=86400)


class V1ApproveMergeInput(StrictModel):
    attempt_id: str = Field(min_length=1, max_length=64)
    commit_sha: str = Field(min_length=1, max_length=64)
    evidence_ref: str = Field(min_length=1, max_length=500)
    merged_sha: str = Field(default="", max_length=64)
    execute_git_merge: bool = False
    reason: str = Field(default="Owner approved merge", min_length=1, max_length=500)


class V1CloseTaskInput(StrictModel):
    close_reason: ShortText


class V1ReasonInput(StrictModel):
    reason: ShortText


class V1ReopenInput(V1ReasonInput):
    attempt_id: str | None = Field(default=None, min_length=1, max_length=64)
    commit_sha: str | None = Field(default=None, min_length=1, max_length=64)


class V1ModelToggleInput(StrictModel):
    enabled: bool | None = None
    effort: str | None = Field(default=None, max_length=32)
    tier: str | None = Field(default=None, max_length=32)
    max_effort_ceiling: str | None = Field(default=None, max_length=32)


class V1AttemptCancelInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    dispatch_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=500)
    force_release: bool = False


class V1ResolveReconcileInput(StrictModel):
    dispatch_id: str = Field(min_length=1, max_length=128)
    observed_status: str = Field(min_length=1, max_length=32)
    commit_sha: str | None = Field(default=None, max_length=64)
    evidence_ref: str | None = Field(default=None, max_length=500)
    reason: str = Field(default="", max_length=300)
    extend_lease_seconds: float = Field(default=300.0, gt=0, le=86400)


class V1ParamEvidenceInput(StrictModel):
    task_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=64)
    dispatch_id: str = Field(min_length=1, max_length=128)
    observed_model: str | None = Field(default=None, max_length=128)
    observed_effort: str | None = Field(default=None, max_length=64)
    observed_provider: str = Field(default="", max_length=128)
    evidence_ref: str = Field(default="", max_length=500)


class V1HandoffRequestInput(StrictModel):
    from_attempt_id: str = Field(min_length=1, max_length=64)
    trigger_reason: str = Field(min_length=1, max_length=64)
    next_step: ShortText
    trigger_detail: str = Field(default="", max_length=500)
    verified_progress: list[ShortText] = Field(default_factory=list, max_length=20)
    evidence_refs: list[str] = Field(default_factory=list, max_length=30)
    todos: list[ShortText] = Field(default_factory=list, max_length=20)
    constraints: list[ShortText] = Field(default_factory=list, max_length=20)
    workspace_path: str = Field(default="", max_length=500)
    candidate_commit_sha: str = Field(default="", max_length=64)
    requested_model: str = Field(default="", max_length=64)
    requested_effort: str | None = Field(default=None, max_length=32)
    requested_client_entrypoint: str = Field(default="", max_length=64)


class V1AttemptStopConfirmInput(StrictModel):
    dispatch_id: str = Field(min_length=1, max_length=128)
    client_state: str = Field(min_length=1, max_length=32)
    evidence_ref: str = Field(min_length=1, max_length=500)


class V1HandoffReconcileInput(StrictModel):
    resolution: str = Field(default="CANCELLED_SAFE_CHECKPOINT", min_length=1, max_length=64)
    reason: ShortText = "original attempt reconciled at safe checkpoint"
    candidate_commit_sha: str = Field(default="", max_length=64)
    evidence_ref: str = Field(default="", max_length=500)
    stop_evidence_event_id: str = Field(default="", max_length=128)


class V1HandoffResumeInput(StrictModel):
    confirmed_repo_sha: str = Field(min_length=1, max_length=64)
    model: str | None = Field(default=None, max_length=64)
    effort: str | None = Field(default=None, max_length=32)
    client_entrypoint: str | None = Field(default=None, max_length=64)
    workspace_path: str | None = Field(default=None, max_length=500)
    lease_seconds: float = Field(default=300.0, gt=0, le=86400)
    override_id: str | None = Field(default=None, max_length=64)
    to_session_id: str | None = Field(default=None, max_length=64)
    to_external_session_ref: str = Field(default="", max_length=256)
    require_new_session: bool = True


class WalletConfirmation(StrictModel):
    challenge: str = Field(pattern="^[a-f0-9]{32}$")


class V1DeepSeekKeyInput(StrictModel):
    api_key: str = Field(min_length=1, max_length=512)


class V1LeaderLeaseAcquireInput(StrictModel):
    holder_binding_id: str = Field(default="", max_length=128)
    holder_model_id: str = Field(default="", max_length=64)
    holder_client_app: str = Field(default="", max_length=64)
    holder_session_id: str = Field(default="", max_length=128)
    ttl_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)
    force: bool = False
    expected_epoch: int | None = Field(default=None, ge=0)
    handoff_note: str = Field(default="", max_length=600)


class V1LeaderLeaseHeartbeatInput(StrictModel):
    holder_binding_id: str = Field(default="", max_length=128)
    epoch: int = Field(ge=0)
    ttl_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)


class V1LeaderLeaseReleaseInput(StrictModel):
    holder_binding_id: str = Field(default="", max_length=128)
    epoch: int | None = Field(default=None, ge=0)
    handoff_note: str = Field(default="", max_length=600)


class V1LeaderStandbyOrderInput(StrictModel):
    standby_order: list[str] = Field(min_length=1, max_length=10)


class V1DesktopHeartbeatInput(StrictModel):
    plugin_version: str = Field(default="1.0", max_length=64)
    capabilities: list[str] = Field(default_factory=list, max_length=20)
    active_sessions: list[str] = Field(default_factory=list, max_length=20)


class V1DesktopAckInput(StrictModel):
    dispatch_id: str = Field(min_length=1, max_length=128)
    external_session_id: str = Field(min_length=1, max_length=128)
    selected_provider: str = Field(default="", max_length=64)
    selected_model: str = Field(default="", max_length=128)
    selected_effort: str = Field(default="", max_length=32)
    recovery_only: bool = False


class V1DesktopAcceptedInput(StrictModel):
    dispatch_id: str = Field(min_length=1, max_length=128)
    external_session_id: str = Field(min_length=1, max_length=128)


class V1DesktopCompleteInput(StrictModel):
    dispatch_id: str = Field(min_length=1, max_length=128)
    external_session_id: str = Field(default="", max_length=128)
    outcome: str = Field(default="COMPLETED", max_length=32)
    final_message: str = Field(default="", max_length=60000)
    error_detail: str = Field(default="", max_length=1000)
    selected_provider: str = Field(default="", max_length=64)
    selected_model: str = Field(default="", max_length=128)
    selected_effort: str = Field(default="", max_length=32)
    delivered_commit_sha: str = Field(default="", max_length=64)
    native_stop_confirmed: bool = False


def _reserve_deepseek_desktop_budget(
    *,
    adapter,
    task_id: str,
    attempt_id: str,
    dispatch_id: str,
    model_id: str,
    effort: str,
    workspace_path: str,
    permission_preset: str,
    override_id: str | None = None,
) -> tuple[dict[str, Any] | None, str, str]:
    """Fail-closed cash-pool BudgetGate preflight + attested account check + atomic reservation.

    Returns `(blocked_gate_or_None, reservation_id, claim_receipt)`.
    """
    if adapter is None or adapter.budget_gate is None:
        return {
            "allowed": False,
            "gate": "budget_gate",
            "code": "BUDGET_GATE_REQUIRED",
            "reason": "DeepSeek 桌面原生融合必须启用现金池 BudgetGate，已拒绝未受控派发",
        }, "", ""
    if getattr(adapter.engine, "require_attested_quota", False) and not adapter._has_attested_harness_identity():
        return {
            "allowed": False,
            "gate": "execution_admission",
            "code": "ACCOUNT_UNVERIFIED",
            "reason": "Harness 登录身份尚未与查询钱包核验，拒绝桌面融合派发",
        }, "", ""
    gate = adapter.check_cash_pool_gate(
        task_id=task_id,
        execution_id=dispatch_id,
        attempt_id=attempt_id,
        allow_v1_override_id=override_id,
    )
    if not gate.get("allowed"):
        return gate, "", ""
    launch_digest = hashlib.sha256(
        json.dumps(
            ["deepseek_harness_desktop", task_id, attempt_id, dispatch_id, model_id, effort, workspace_path, permission_preset],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    resv = adapter.budget_gate.reserve(
        launch_digest=launch_digest,
        assignee="deepseek",
        model=model_id,
        execution_id=dispatch_id,
    )
    if not resv.get("allow"):
        return {
            "allowed": False,
            "gate": "budget_gate",
            "code": str(resv.get("code") or "QUOTA_UNKNOWN"),
            "reason": str(resv.get("reason") or "DeepSeek cash-pool reservation denied"),
        }, "", ""
    reservation_id = str(resv.get("reservation_id") or "")
    claim = adapter.budget_gate.consume_launch(
        reservation_id,
        execution_id=dispatch_id,
        model=model_id,
        launch_digest=launch_digest,
    )
    if not claim.get("allow"):
        adapter.budget_gate.release(reservation_id, reason="desktop_launch_claim_denied")
        return {
            "allowed": False,
            "gate": "budget_gate",
            "code": str(claim.get("code") or "RESERVATION_CLAIM_DENIED"),
            "reason": str(claim.get("reason") or "DeepSeek reservation claim denied"),
        }, "", ""
    return None, reservation_id, str(claim.get("receipt") or "")


def _mask_api_key(key: str) -> str:
    clean = key.strip()
    if len(clean) < 8:
        return "••••"
    if clean.startswith("sk-"):
        return f"sk-••••{clean[-4:]}"
    return f"••••{clean[-4:]}"


def _validate_deepseek_api_key(raw: Any) -> str:
    if not isinstance(raw, str):
        raise Problem(422, "DEEPSEEK_API_KEY 必须为字符串")
    cleaned = raw.strip()
    if not (8 <= len(cleaned) <= 256):
        raise Problem(422, "DEEPSEEK_API_KEY 长度必须在 8 到 256 个字符之间")
    if not cleaned.isascii():
        raise Problem(422, "DEEPSEEK_API_KEY 必须仅包含 ASCII 字符")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise Problem(422, "DEEPSEEK_API_KEY 不能包含空白或控制字符")
    return cleaned


def _write_secret_file_atomic(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_usable_key_str(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not (8 <= len(cleaned) <= 256) or not cleaned.isascii():
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    return cleaned


def _is_hex_sha(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if re.fullmatch(r"[0-9a-fA-F]{7,64}", cleaned):
        return cleaned
    return None


def _read_worktree_head_sha(worktree_path: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", worktree_path, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return _is_hex_sha(proc.stdout)


def _summarize_deepseek_collect(res: dict[str, Any], raw_key: str) -> dict[str, Any]:
    err = res.get("error")
    if isinstance(err, str) and raw_key and raw_key in err:
        err = err.replace(raw_key, _mask_api_key(raw_key))
    return {
        "ok": bool(res.get("ok")),
        "is_available": res.get("is_available"),
        "target_currency": res.get("target_currency"),
        "target_total": res.get("target_total"),
        "code": res.get("code"),
        "error": err,
    }


def build_scheduler_dispatchers(
    *,
    app_state_getter: Callable[[], Any],
    engine: V1ControlEngine,
    orchestrator=None,
    codex_adapter=None,
    deepseek_adapter=None,
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Build auto-QA and auto-rework callbacks for PipelineScheduler (Codex CLI & DeepSeek Headless)."""

    def _resolve_workspace(task: dict[str, Any], attempt: dict[str, Any]) -> str:
        resolved = str(attempt.get("workspace_path") or task.get("workspace_path") or "").strip()
        if not resolved and task.get("repo_ref"):
            repo_ref_str = str(task.get("repo_ref") or "").strip()
            if orchestrator is not None:
                mapped_repo = orchestrator.resolve_repo_path(repo_ref_str)
                if mapped_repo:
                    resolved = str(mapped_repo)
            if not resolved:
                try:
                    repo_path = Path(repo_ref_str)
                    if repo_path.is_absolute() and repo_path.is_dir():
                        resolved = str(repo_path)
                except OSError:
                    pass
        return resolved

    def _track_bg_task(coro) -> None:
        state = app_state_getter()
        bg_tasks = getattr(state, "codex_bg_tasks", None)
        if bg_tasks is None:
            bg_tasks = set()
            setattr(state, "codex_bg_tasks", bg_tasks)
        bg_task = asyncio.create_task(coro)
        bg_tasks.add(bg_task)
        bg_task.add_done_callback(bg_tasks.discard)

    async def auto_qa_dispatcher(
        *,
        task: dict[str, Any],
        attempt_id: str,
        commit_sha: str,
        reviewer_model: str,
        reviewer_effort: str | None,
        dispatch_id: str,
    ) -> dict[str, Any]:
        # Pre-check unattended background capability BEFORE occupying any concurrency slot!
        qa_profile = engine.profiles.get(reviewer_model)
        is_codex_qa = qa_profile is not None and qa_profile.pool == "work_codex"
        is_deepseek_qa = qa_profile is not None and qa_profile.pool == "deepseek"
        if not is_codex_qa and not is_deepseek_qa:
            return {
                "escalated": True,
                "code": "INTERACTIVE_DISPATCH_REQUIRED",
                "detail": f"复核模型 {reviewer_model} 不支持无人值守后台拉起，需由活跃会话或 Owner 手动派发（未占槽）",
            }
        state = app_state_getter()
        active_codex_adapter = getattr(state, "codex_adapter", None) or codex_adapter
        active_dsh_adapter = getattr(state, "deepseek_adapter", None) or deepseek_adapter
        active_desktop_fusion = getattr(state, "desktop_fusion", None)
        ds_desktop_online = bool(active_desktop_fusion is not None and active_desktop_fusion.is_online("deepseek_harness"))
        def _codex_ready(adapter) -> bool:
            return (
                adapter is not None
                and getattr(adapter, "_runner", None) is not None
                and bool(getattr(adapter, "codex_exe", ""))
            )

        if is_codex_qa and not _codex_ready(active_codex_adapter):
            return {"escalated": True, "code": "ADAPTER_UNAVAILABLE", "detail": "Codex CLI 执行器未就绪（未占槽）"}
        if is_deepseek_qa and not ds_desktop_online and (active_dsh_adapter is None or not active_dsh_adapter.is_headless_ready()):
            return {
                "escalated": True,
                "code": "EXECUTION_ADMISSION_REQUIRED",
                "detail": "DeepSeek 桌面原生插件未在线且 Headless 执行器未就绪，无法自动拉起复核（未占槽）",
            }

        qa_entrypoint = "deepseek_harness_desktop" if (is_deepseek_qa and ds_desktop_online) else ""
        result = engine.dispatch_qa_review(
            actor="scheduler",
            task_id=task["task_id"],
            dispatch_id=dispatch_id,
            target_commit_sha=commit_sha or None,
            model=reviewer_model,
            effort=reviewer_effort,
            lease_seconds=900.0,
            client_entrypoint=qa_entrypoint,
        )
        if result["outcome"] == "ALREADY_ACCEPTED":
            return result

        attempt = result["attempt"]

        target_sha = str(result.get("target_commit_sha") or commit_sha or "")
        prepared_wt_path: str | None = None
        launch_started = False
        try:
            if orchestrator is not None:
                wt_info = await asyncio.to_thread(
                    orchestrator.prepare_worktree_for_attempt,
                    task=task,
                    attempt=attempt,
                    checkout_sha=target_sha,
                )
                if wt_info is not None:
                    attempt = wt_info["attempt"]
                    prepared_wt_path = wt_info["worktree_path"]

            resolved_workspace = _resolve_workspace(task, attempt)
            if not resolved_workspace:
                engine.pause_qa_review(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason="auto-QA requires authorized workspace_path or isolated worktree",
                    source="scheduler",
                )
                return {"escalated": True, "code": "WORKSPACE_REQUIRED", "detail": "缺少授权工作区"}

            resolved_effort = str(attempt.get("effort") or reviewer_effort or "medium").strip().lower()
            if is_codex_qa:
                pre_gate = await asyncio.to_thread(
                    active_codex_adapter.check_quota_gate,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    allow_v1_override_id=None,
                    require_attempt=True,
                    requested_model=attempt["model_id"],
                    requested_effort=resolved_effort,
                )
            elif ds_desktop_online:
                blocked_gate, resv_id, claim_rcpt = await asyncio.to_thread(
                    _reserve_deepseek_desktop_budget,
                    adapter=active_dsh_adapter,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    model_id=attempt["model_id"],
                    effort=resolved_effort,
                    workspace_path=resolved_workspace,
                    permission_preset="read-only",
                )
                pre_gate = {"allowed": True} if blocked_gate is None else blocked_gate
            else:
                pre_gate = await asyncio.to_thread(
                    active_dsh_adapter.check_cash_pool_gate,
                    task_id=task["task_id"],
                    execution_id=attempt["dispatch_id"],
                    attempt_id=attempt["attempt_id"],
                )
            if not pre_gate.get("allowed"):
                if prepared_wt_path and orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                gate_code = str(pre_gate.get("code") or "QUOTA_UNKNOWN")
                gate_reason = str(pre_gate.get("reason") or "QA gate blocked launch")
                engine.pause_qa_review(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"auto-QA gate blocked: {gate_code}: {gate_reason}",
                    source="scheduler",
                )
                return {"escalated": True, "code": gate_code, "detail": gate_reason}

            criteria_lines = "\n".join(f"- {c}" for c in (task.get("acceptance_criteria") or []))
            prompt = (
                f"[QA_READONLY {task['task_id']}/{attempt['attempt_id']}/{attempt['dispatch_id']}] "
                f"请对目标提交 {target_sha or '(未指定)'} 执行只读独立复核：{task.get('objective') or ''}\n"
                f"上下文：{task.get('context') or ''}\n"
                f"验收标准：\n{criteria_lines}"
            ).strip()
            if is_deepseek_qa and ds_desktop_online:
                verdict_example = json.dumps({"verdict": "PASS", "checked_sha": target_sha, "findings": []})
                qa_prompt = (
                    f"{prompt}\n\nEnd your final message with one fenced JSON verdict. "
                    "Use PASS only if the checkout matches the target SHA and the candidate passes review. "
                    "Use FAIL for defects in that candidate and include at least one concrete finding. "
                    "If the SHA cannot be verified or review is inconclusive, omit the verdict block. "
                    "Set checked_sha to the full SHA you actually reviewed. Use only these fields:\n"
                    f"```json\n{verdict_example}\n```"
                )
                active_desktop_fusion.enqueue_job(
                    client_app="deepseek_harness",
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    mode="qa_readonly",
                    title=f"[MeowAI QA] {str(task.get('objective') or task['task_id'])[:64]}",
                    prompt=qa_prompt,
                    worktree_path=resolved_workspace,
                    model_id=attempt["model_id"],
                    effort=resolved_effort,
                    permission_preset="read-only",
                    timeout_ms=600_000,
                    repo_ref=str(task.get("repo_ref") or ""),
                    target_commit_sha=target_sha,
                    reservation_id=resv_id,
                    claim_receipt=claim_rcpt,
                )
                launch_started = True
                return {"outcome": "ACCEPTED_ASYNC", "entrypoint": "deepseek_harness_desktop", "attempt": engine.get_attempt(attempt["attempt_id"])}
            tid_bg = task["task_id"]
            aid_bg = attempt["attempt_id"]
            did_bg = attempt["dispatch_id"]
            model_bg = attempt["model_id"]
            wt_bg = prepared_wt_path
            repo_bg = str(task.get("repo_ref") or "")
            adapter_source = "codex_cli_adapter" if is_codex_qa else "deepseek_adapter"

            async def _run_auto_qa_bg() -> None:
                try:
                    verdict_example = json.dumps({"verdict": "PASS", "checked_sha": target_sha, "findings": []})
                    qa_prompt = (
                        f"{prompt}\n\nEnd your final message with one fenced JSON verdict. "
                        "Use PASS only if the checkout matches the target SHA and the candidate passes review. "
                        "Use FAIL for defects in that candidate and include at least one concrete finding. "
                        "If the SHA cannot be verified or review is inconclusive, omit the verdict block. "
                        "Set checked_sha to the full SHA you actually reviewed. Use only these fields:\n"
                        f"```json\n{verdict_example}\n```"
                    )
                    if is_codex_qa:
                        runner_res = await asyncio.to_thread(
                            active_codex_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=qa_prompt,
                            workspace_path=resolved_workspace,
                            entrypoint="codex_cli_exec",
                            model_id=model_bg,
                            effort=resolved_effort,
                            override_id=None,
                            sandbox_mode="read-only",
                            timeout_seconds=600.0,
                        )
                    else:
                        runner_res = await asyncio.to_thread(
                            active_dsh_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=qa_prompt,
                            workspace_path=resolved_workspace,
                            entrypoint="deepseek_harness_headless",
                            model_id=model_bg,
                            effort=resolved_effort,
                            permission_mode="read-only",
                            override_id=None,
                            timeout_seconds=600.0,
                        )
                    outcome = str(runner_res.get("outcome") or "")
                    report_id = f"{'codex' if is_codex_qa else 'dsh'}-qa-{aid_bg}"
                    if outcome == "COMPLETED":
                        default_ev = f"{'codex' if is_codex_qa else 'dsh'}-exit://{aid_bg}"
                        stop_ev = (runner_res.get("stop_confirmation") or {}).get("evidence_ref") or default_ev
                        try:
                            if runner_res.get("final_message_truncated"):
                                raise ValueError("QA final message was truncated")
                            verdict = parse_codex_qa_verdict(str(runner_res.get("final_message") or ""), target_sha)
                            passed = verdict["verdict"] == "PASS"
                            extra_ref = (
                                {"thread_id": runner_res.get("thread_id") or ""}
                                if is_codex_qa
                                else {"external_session_id": runner_res.get("external_session_id") or ""}
                            )
                            engine.receive_client_report(
                                task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, report_id=report_id,
                                event_type="QA_PASSED" if passed else "QA_FAILED",
                                payload={
                                    **verdict,
                                    "verdict": "PASSED" if passed else "FAILED",
                                    **({} if passed else {"failure_kind": "candidate"}),
                                    **extra_ref,
                                },
                                commit_sha=verdict["checked_sha"],
                                evidence_ref=str(stop_ev),
                                source=adapter_source,
                                worktree_manager=orchestrator.worktree_manager if orchestrator else None,
                            )
                        except (ValueError, RecursionError, EngineError) as exc:
                            reason = f"{exc.code}: {exc.detail}" if isinstance(exc, EngineError) else str(exc)
                            engine.pause_qa_review(
                                attempt_id=aid_bg, dispatch_id=did_bg,
                                reason=reason[:500], source=adapter_source,
                            )
                            engine.enqueue_pipeline_event(
                                task_id=tid_bg, attempt_id=aid_bg,
                                event_type="PIPELINE_ESCALATED",
                                idempotency_key=f"escalate-qa-verdict-{aid_bg}",
                                payload={"code": "QA_VERDICT_INVALID", "stage": "auto_qa", "reason": reason[:300]},
                            )
                    elif outcome in ("UNCERTAIN", "SUPPRESSED_DUPLICATE"):
                        engine.hold_uncertain_dispatch(attempt_id=aid_bg, dispatch_id=did_bg, source=adapter_source)
                    else:
                        if wt_bg and orchestrator is not None:
                            await asyncio.to_thread(
                                orchestrator.cleanup_attempt_worktree,
                                repo_ref=repo_bg, worktree_path=wt_bg,
                            )
                        fail_detail = str(
                            (runner_res.get("launch") or {}).get("detail")
                            or (runner_res.get("gate") or {}).get("reason")
                            or f"auto-QA outcome={outcome} exit_code={runner_res.get('exit_code')}"
                        )
                        engine.pause_qa_review(
                            attempt_id=aid_bg, dispatch_id=did_bg,
                            reason=fail_detail, source=adapter_source,
                        )
                        engine.enqueue_pipeline_event(
                            task_id=tid_bg, attempt_id=aid_bg,
                            event_type="PIPELINE_ESCALATED",
                            idempotency_key=f"escalate-qa-failedlaunch-{aid_bg}",
                            payload={"code": "QA_LAUNCH_FAILED", "stage": "auto_qa", "reason": fail_detail[:300]},
                        )
                except (Exception, asyncio.CancelledError):
                    try:
                        engine.hold_uncertain_dispatch(attempt_id=aid_bg, dispatch_id=did_bg, source=adapter_source)
                    except Exception:
                        pass

            launch_started = True
            _track_bg_task(_run_auto_qa_bg())
            return {"outcome": "ACCEPTED_ASYNC", "attempt": engine.get_attempt(aid_bg)}
        except (Exception, asyncio.CancelledError) as exc:
            if launch_started:
                engine.hold_uncertain_dispatch(attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"], source="scheduler")
                raise
            if prepared_wt_path and orchestrator is not None:
                await asyncio.to_thread(
                    orchestrator.cleanup_attempt_worktree,
                    repo_ref=str(task.get("repo_ref") or ""), worktree_path=prepared_wt_path,
                )
            engine.pause_qa_review(
                attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                reason=f"auto-QA failed: {exc}", source="scheduler",
            )
            return {"escalated": True, "code": "QA_LAUNCH_ERROR", "detail": str(exc)[:300]}

    async def auto_rework_dispatcher(
        *,
        task: dict[str, Any],
        failed_attempt_id: str,
        dev_attempt: dict[str, Any],
        trigger_event: str,
        trigger_payload: dict[str, Any],
        next_effort: str,
        rework_index: int,
        dispatch_id: str,
    ) -> dict[str, Any]:
        model_id = str(dev_attempt["model_id"])
        prof = engine.profiles.get(model_id)
        is_codex = prof is not None and prof.pool == "work_codex"
        is_deepseek = prof is not None and prof.pool == "deepseek"
        if not is_codex and not is_deepseek:
            return {
                "escalated": True,
                "code": "INTERACTIVE_DISPATCH_REQUIRED",
                "detail": f"执行模型 {model_id} 不支持无人值守后台返工，需人工或活跃会话介入（未占槽）",
            }
        state = app_state_getter()
        active_codex_adapter = getattr(state, "codex_adapter", None) or codex_adapter
        active_dsh_adapter = getattr(state, "deepseek_adapter", None) or deepseek_adapter
        active_desktop_fusion = getattr(state, "desktop_fusion", None)
        ds_desktop_online = bool(active_desktop_fusion is not None and active_desktop_fusion.is_online("deepseek_harness"))
        if is_codex and (
            active_codex_adapter is None
            or getattr(active_codex_adapter, "_runner", None) is None
            or not getattr(active_codex_adapter, "codex_exe", "")
        ):
            return {"escalated": True, "code": "ADAPTER_UNAVAILABLE", "detail": "Codex CLI 执行器未就绪（未占槽）"}
        if is_deepseek and not ds_desktop_online and (active_dsh_adapter is None or not active_dsh_adapter.is_headless_ready()):
            return {
                "escalated": True,
                "code": "EXECUTION_ADMISSION_REQUIRED",
                "detail": "DeepSeek 桌面原生插件未在线且 Headless 执行器未就绪，无法自动返工（未占槽）",
            }

        default_ep = (
            "codex_cli_exec"
            if is_codex
            else ("deepseek_harness_desktop" if ds_desktop_online else "deepseek_harness_headless")
        )
        entrypoint = default_ep if (is_deepseek and ds_desktop_online) else str(dev_attempt.get("client_entrypoint") or default_ep)
        result = engine.dispatch_attempt(
            actor="scheduler",
            task_id=task["task_id"],
            dispatch_id=dispatch_id,
            model=model_id,
            effort=next_effort,
            lease_seconds=1200.0,
            client_entrypoint=entrypoint,
        )
        if result["outcome"] == "ALREADY_ACCEPTED":
            return result

        attempt = result["attempt"]

        prepared_wt_path: str | None = None
        wt_info: dict[str, Any] | None = None
        launch_started = False
        try:
            checkout_sha = str(dev_attempt.get("commit_sha") or "").strip() or None
            if orchestrator is not None:
                wt_info = await asyncio.to_thread(
                    orchestrator.prepare_worktree_for_attempt,
                    task=task, attempt=attempt, checkout_sha=checkout_sha,
                )
                if wt_info is not None:
                    attempt = wt_info["attempt"]
                    prepared_wt_path = wt_info["worktree_path"]

            resolved_workspace = _resolve_workspace(task, attempt)
            if not resolved_workspace:
                engine.fail_attempt(
                    attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                    reason="auto-rework requires authorized workspace", source="scheduler",
                )
                return {"escalated": True, "code": "WORKSPACE_REQUIRED", "detail": "缺少授权工作区"}

            if is_codex:
                pre_gate = await asyncio.to_thread(
                    active_codex_adapter.check_quota_gate,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    allow_v1_override_id=None,
                    require_attempt=True,
                    requested_model=attempt["model_id"],
                    requested_effort=next_effort,
                )
            elif ds_desktop_online:
                is_ro_rework = not str(task.get("verify_cmd_id") or "").strip()
                has_wr_rework = bool(
                    not is_ro_rework and prepared_wt_path and wt_info is not None and str(task.get("base_sha") or "").strip()
                )
                blocked_gate, rw_resv_id, rw_claim_rcpt = await asyncio.to_thread(
                    _reserve_deepseek_desktop_budget,
                    adapter=active_dsh_adapter,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    model_id=attempt["model_id"],
                    effort=next_effort,
                    workspace_path=resolved_workspace,
                    permission_preset="workspace-write" if has_wr_rework else "read-only",
                )
                pre_gate = {"allowed": True} if blocked_gate is None else blocked_gate
            else:
                pre_gate = await asyncio.to_thread(
                    active_dsh_adapter.check_cash_pool_gate,
                    task_id=task["task_id"],
                    execution_id=attempt["dispatch_id"],
                    attempt_id=attempt["attempt_id"],
                )
            if not pre_gate.get("allowed"):
                if prepared_wt_path and orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""), worktree_path=prepared_wt_path,
                    )
                gate_code = str(pre_gate.get("code") or "QUOTA_UNKNOWN")
                gate_reason = str(pre_gate.get("reason") or "auto-rework gate blocked launch")
                engine.fail_attempt(
                    attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                    reason=f"auto-rework gate blocked: {gate_code}: {gate_reason}", source="scheduler",
                )
                return {"escalated": True, "code": gate_code, "detail": gate_reason}

            criteria_lines = "\n".join(f"- {c}" for c in (task.get("acceptance_criteria") or []))
            failure_context = json.dumps(
                {
                    "rework_index": rework_index,
                    "trigger_event": trigger_event,
                    "failed_attempt_id": failed_attempt_id,
                    "previous_commit_sha": dev_attempt.get("commit_sha"),
                    "details": trigger_payload,
                },
                ensure_ascii=False,
            )
            prompt = (
                f"[{task['task_id']}/{attempt['attempt_id']}/{attempt['dispatch_id']}] "
                f"[AUTO-REWORK #{rework_index}] {task.get('objective') or ''}\n"
                f"上下文：{task.get('context') or ''}\n"
                f"验收标准：\n{criteria_lines}\n\n"
                f"上一次验证/复核失败原因（请针对性修复后确保测试通过）：\n{failure_context}"
            ).strip()

            tid_bg = task["task_id"]
            aid_bg = attempt["attempt_id"]
            did_bg = attempt["dispatch_id"]
            model_bg = attempt["model_id"]
            wt_bg = prepared_wt_path
            repo_bg = str(task.get("repo_ref") or "")
            is_readonly_task = not str(task.get("verify_cmd_id") or "").strip()
            has_isolated_write_ws = bool(
                not is_readonly_task and wt_bg and wt_info is not None and str(task.get("base_sha") or "").strip()
            )
            sandbox_bg = "workspace-write" if has_isolated_write_ws else "read-only"
            timeout_bg = (900.0 if is_codex else 600.0) if has_isolated_write_ws else 600.0
            adapter_source = "codex_cli_adapter" if is_codex else "deepseek_adapter"
            if has_isolated_write_ws:
                engine.ensure_codex_write_lease(
                    task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, minimum_seconds=timeout_bg + 300.0,
                )

            if is_deepseek and ds_desktop_online:
                active_desktop_fusion.enqueue_job(
                    client_app="deepseek_harness",
                    task_id=tid_bg,
                    attempt_id=aid_bg,
                    dispatch_id=did_bg,
                    mode="write" if has_isolated_write_ws else "readonly",
                    title=f"[MeowAI 返工#{rework_index}] {str(task.get('objective') or tid_bg)[:60]}",
                    prompt=prompt,
                    worktree_path=resolved_workspace,
                    model_id=model_bg,
                    effort=next_effort,
                    permission_preset=sandbox_bg,
                    timeout_ms=int(timeout_bg * 1000),
                    repo_ref=repo_bg,
                    repo_path=str(wt_info["repo_path"]) if wt_info is not None else "",
                    base_sha=str(wt_info["base_sha"]) if wt_info is not None else str(task.get("base_sha") or ""),
                    reservation_id=rw_resv_id,
                    claim_receipt=rw_claim_rcpt,
                )
                launch_started = True
                return {"outcome": "ACCEPTED_ASYNC", "entrypoint": "deepseek_harness_desktop", "attempt": engine.get_attempt(aid_bg)}

            def _submit_managed_worktree() -> str:
                if not has_isolated_write_ws or wt_info is None or wt_bg is None:
                    raise WorktreeError("WORKTREE_REQUIRED", "auto-rework requires a managed worktree")
                return orchestrator.worktree_manager.submit_attempt_worktree(
                    repo_path=wt_info["repo_path"], worktree_path=wt_bg, base_sha=wt_info["base_sha"],
                )

            async def _run_rework_bg() -> None:
                try:
                    if is_codex:
                        runner_res = await asyncio.to_thread(
                            active_codex_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=prompt,
                            workspace_path=resolved_workspace,
                            entrypoint=entrypoint or "codex_cli_exec",
                            model_id=model_bg,
                            effort=next_effort,
                            override_id=None,
                            sandbox_mode=sandbox_bg,
                            timeout_seconds=timeout_bg,
                        )
                    else:
                        runner_res = await asyncio.to_thread(
                            active_dsh_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=prompt,
                            workspace_path=resolved_workspace,
                            entrypoint=entrypoint or "deepseek_harness_headless",
                            model_id=model_bg,
                            effort=next_effort,
                            permission_mode=sandbox_bg,
                            override_id=None,
                            timeout_seconds=timeout_bg,
                        )
                    outcome = str(runner_res.get("outcome") or "")
                    report_id = f"{'codex' if is_codex else 'dsh'}-{aid_bg}"
                    if outcome == "GATE_BLOCKED":
                        if wt_bg and orchestrator is not None:
                            await asyncio.to_thread(
                                orchestrator.cleanup_attempt_worktree,
                                repo_ref=repo_bg, worktree_path=wt_bg,
                            )
                        gate_info = runner_res.get("gate") or {}
                        gate_code = str(gate_info.get("code") or "QUOTA_UNKNOWN")
                        gate_reason = str(gate_info.get("reason") or "auto-rework gate blocked")
                        engine.fail_attempt(
                            attempt_id=aid_bg, dispatch_id=did_bg,
                            reason=f"auto-rework gate blocked: {gate_code}: {gate_reason}",
                            source=adapter_source,
                        )
                        engine.enqueue_pipeline_event(
                            task_id=tid_bg, attempt_id=aid_bg,
                            event_type="PIPELINE_ESCALATED",
                            idempotency_key=f"escalate-rework-gate-{aid_bg}",
                            payload={"code": gate_code, "stage": "auto_rework", "reason": gate_reason[:300]},
                        )
                    elif outcome == "COMPLETED":
                        default_ev = f"{'codex' if is_codex else 'dsh'}-exit://{aid_bg}"
                        stop_ev = (runner_res.get("stop_confirmation") or {}).get("evidence_ref") or default_ev
                        completion = {
                            "entrypoint": entrypoint or default_ep,
                            "thread_id": runner_res.get("thread_id") or "",
                            "external_session_id": runner_res.get("external_session_id") or "",
                            "exit_code": runner_res.get("exit_code", 0),
                            "final_message": runner_res.get("final_message") or "",
                        }
                        report_scope = dict(
                            task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, report_id=report_id,
                            evidence_ref=str(stop_ev),
                        )
                        try:
                            submit_fn_engine = (
                                engine.submit_codex_worktree if is_codex else engine.submit_deepseek_worktree
                            )
                            await asyncio.to_thread(
                                submit_fn_engine,
                                **report_scope, submit_fn=_submit_managed_worktree, payload=completion,
                            )
                        except (EngineError, WorktreeError, OSError, subprocess.TimeoutExpired) as exc:
                            if isinstance(exc, EngineError) and exc.code == "INVALID_STATE":
                                return
                            engine.receive_client_report(
                                **report_scope, event_type="FAILED", source=adapter_source,
                                payload={**completion, "reason": str(exc)[:500]},
                            )
                    elif outcome in ("UNCERTAIN", "SUPPRESSED_DUPLICATE"):
                        engine.hold_uncertain_dispatch(attempt_id=aid_bg, dispatch_id=did_bg, source=adapter_source)
                    else:
                        if outcome == "FAILED_NOT_STARTED" and wt_bg and orchestrator is not None:
                            await asyncio.to_thread(
                                orchestrator.cleanup_attempt_worktree,
                                repo_ref=repo_bg, worktree_path=wt_bg,
                            )
                        fail_detail = str(
                            (runner_res.get("launch") or {}).get("detail")
                            or f"auto-rework outcome={outcome} exit_code={runner_res.get('exit_code')}"
                        )
                        if outcome == "FAILED_NOT_STARTED":
                            engine.fail_attempt(
                                attempt_id=aid_bg, dispatch_id=did_bg,
                                reason=fail_detail[:500], source=adapter_source,
                            )
                        else:
                            engine.receive_client_report(
                                task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, report_id=report_id,
                                event_type="FAILED",
                                payload={"entrypoint": entrypoint, "outcome": outcome, "reason": fail_detail},
                                source=adapter_source,
                            )
                        engine.enqueue_pipeline_event(
                            task_id=tid_bg, attempt_id=aid_bg,
                            event_type="PIPELINE_ESCALATED",
                            idempotency_key=f"escalate-rework-failed-{aid_bg}",
                            payload={"code": outcome or "REWORK_FAILED", "stage": "auto_rework", "reason": fail_detail[:300]},
                        )
                except (Exception, asyncio.CancelledError):
                    try:
                        engine.hold_uncertain_dispatch(attempt_id=aid_bg, dispatch_id=did_bg, source=adapter_source)
                    except Exception:
                        pass

            launch_started = True
            _track_bg_task(_run_rework_bg())
            return {"outcome": "ACCEPTED_ASYNC", "attempt": engine.get_attempt(aid_bg)}
        except (Exception, asyncio.CancelledError) as exc:
            if launch_started:
                engine.hold_uncertain_dispatch(attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"], source="scheduler")
                raise
            if prepared_wt_path and orchestrator is not None:
                await asyncio.to_thread(
                    orchestrator.cleanup_attempt_worktree,
                    repo_ref=str(task.get("repo_ref") or ""), worktree_path=prepared_wt_path,
                )
            engine.fail_attempt(
                attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                reason=f"auto-rework failed: {exc}", source="scheduler",
            )
            return {"escalated": True, "code": "REWORK_LAUNCH_ERROR", "detail": str(exc)[:300]}

    return auto_qa_dispatcher, auto_rework_dispatcher


def build_v1_engine_routes(
    engine: V1ControlEngine,
    *,
    resolve_auth: Callable[[Request], tuple[str, Any]],
    owner_only: Callable[[str, Any], None],
    idem_regex,
    confirm_owner: Callable[[Request], None] | None = None,
    orchestrator=None,
    deepseek_key_file: Path | None = None,
    subscription_view=None,
    deepseek_adapter=None,
    codex_adapter=None,
    scheduler: PipelineScheduler | None = None,
    desktop_fusion=None,
) -> list[Route]:
    def require_owner(r: Request) -> None:
        if confirm_owner is not None:
            confirm_owner(r)
        else:
            owner_only(*resolve_auth(r))

    def require_verified_read_auth(r: Request) -> tuple[str, Any]:
        bearer, sess = resolve_auth(r)
        if sess is not None:
            return bearer, sess
        try:
            owner_only(bearer, None)
            return bearer, None
        except Problem:
            pass
        cockpit = getattr(r.app.state, "cockpit", None)
        if cockpit is not None and bearer:
            supplied = bearer.partition(" ")[2]
            try:
                cockpit.verify_mcp_binding(supplied)
                return bearer, None
            except (Problem, EngineError):
                pass
        raise Problem(403, "无效的 Bearer 凭据，仅接受已配置的 Owner 凭据或有效 MCP 绑定凭据")

    def require_control_auth(r: Request) -> tuple[str, Any]:
        bearer, sess = resolve_auth(r)
        if sess is not None:
            if getattr(sess, "role", None) not in ("owner", "leader"):
                raise Problem(403, "This operation requires an Owner or Leader session")
            return bearer, sess
        owner_only(bearer, sess)
        return bearer, None

    def _parse_leader_epoch_header(r: Request) -> int | None:
        raw = (r.headers.get("x-leader-epoch") or "").strip()
        if not raw:
            return None
        if not raw.isdigit():
            raise Problem(422, "X-Leader-Epoch 必须为非负整数")
        return int(raw)

    def require_leader_or_control_with_binding(r: Request) -> tuple[str, Any, str, dict[str, Any] | None, int | None]:
        claimed_epoch = _parse_leader_epoch_header(r)
        bearer, sess = resolve_auth(r)
        if sess is not None:
            if getattr(sess, "role", None) not in ("owner", "leader"):
                raise Problem(403, "This operation requires an Owner or Leader session")
            return bearer, sess, sess.role, None, claimed_epoch
        try:
            owner_only(bearer, None)
            return bearer, None, "owner", None, claimed_epoch
        except Problem:
            pass
        cockpit = getattr(r.app.state, "cockpit", None)
        if cockpit is not None and bearer:
            supplied = bearer.partition(" ")[2]
            try:
                binding = cockpit.verify_mcp_binding(supplied)
            except (Problem, EngineError):
                binding = None
            if binding is not None:
                if team_plan.leader_member(r.app, binding):
                    return bearer, None, "leader", binding, claimed_epoch
                raise Problem(403, "仅 Owner 登记的 Leader MCP 绑定可执行协调操作")
        raise Problem(403, "需要 Owner 凭据、Leader 本机会话或 Owner 登记的 Leader MCP 绑定")

    def require_leader_or_control_auth(r: Request) -> tuple[str, Any, str]:
        bearer, sess, actor, _binding, _epoch = require_leader_or_control_with_binding(r)
        return bearer, sess, actor

    def _effective_leader_binding_id(sess: Any, actor: str, binding: dict[str, Any] | None) -> str | None:
        if binding is not None:
            return binding["binding_id"]
        if sess is not None and actor != "owner":
            return f"web:{sess.session_id[:16]}"
        return None

    def resolve_scoped_mcp_binding(r: Request) -> dict[str, Any]:
        bearer, sess = resolve_auth(r)
        if sess is not None or not bearer:
            raise Problem(403, "MCP 回报仅接受客户端+会话绑定的独立 Bearer 凭据")
        cockpit = getattr(r.app.state, "cockpit", None)
        if cockpit is None:
            raise Problem(503, "会话舱 MCP 绑定服务未初始化")
        return cockpit.verify_mcp_binding(bearer.partition(" ")[2])

    default_ds_cred_state = {"lock": threading.Lock(), "generation": 0}

    async def subscriptions_endpoint(r: Request):
        require_leader_or_control_auth(r)
        if subscription_view is None:
            raise Problem(503, "未接入套餐读数")
        return JSONResponse(await subscription_view(), headers={"Cache-Control": "no-store"})

    def registered_repositories() -> list[dict[str, str]]:
        if orchestrator is None:
            return []
        git = orchestrator.worktree_manager._run_git
        repos = []
        for repo_ref, path in sorted(orchestrator.repo_map.items()):
            head = ""
            try:
                top = git(path, "rev-parse", "--show-toplevel").stdout.strip()
                if Path(top).resolve() == path.resolve():
                    head = git(path, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
            except (WorktreeError, OSError, subprocess.SubprocessError, RuntimeError):
                pass
            repos.append({"repo_ref": repo_ref, "head_sha": head})
        return repos

    def occupied_slots() -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in ACTIVE_ATTEMPT_STATUSES)
        with engine._lock:
            rows = engine._conn.execute(
                f"""SELECT a.pool_id, a.attempt_id, a.task_id, a.dispatch_id, a.status, a.cancel_requested, t.objective
                    FROM attempts a JOIN tasks t ON t.task_id = a.task_id
                    WHERE a.status IN ({marks}) ORDER BY a.created_at""",
                ACTIVE_ATTEMPT_STATUSES,
            ).fetchall()
        return [dict(row) for row in rows]

    async def overview_endpoint(r: Request):
        require_verified_read_auth(r)
        tasks = engine.list_tasks(limit=50, with_attempt=True)
        with engine._lock:
            pools = engine.list_pool_states()
            slots = occupied_slots()
        overrides = engine.list_overrides(limit=25)
        events = engine.list_events(limit=60, latest=True)
        return JSONResponse(
            {
                "tasks": tasks,
                "local_only": r.app.state.local_only,
                "schema_version": engine.schema_version,
                "pools": pools,
                "occupied_slots": slots,
                "registered_repos": await asyncio.to_thread(registered_repositories),
                "verify_commands": list(orchestrator.verifier.allowed_commands) if orchestrator else [],
                "overrides": overrides,
                "events": events,
                "profiles": {
                    "schema_version": engine.profiles.schema_version,
                    "phase": engine.profiles.phase,
                    "active_route_models": list(engine.profiles.active_route_models),
                    "qa_route_models": list(engine.profiles.qa_route_models),
                    "models": engine.profiles.list_profiles(),
                },
                "client_capabilities": engine.get_client_capabilities(),
                "leader_lease": engine.get_leader_lease(),
                "desktop_fusion": (
                    (getattr(r.app.state, "desktop_fusion", None) or desktop_fusion).status_snapshot()
                    if (getattr(r.app.state, "desktop_fusion", None) or desktop_fusion) is not None
                    else {"heartbeat_ttl_seconds": 45.0, "clients": {}}
                ),
            }
        )

    async def tasks_endpoint(r: Request):
        if r.method == "GET":
            require_verified_read_auth(r)
            status_filter = r.query_params.get("status")
            limit = integer(r, "limit", 50, 1, 200)
            return JSONResponse({"tasks": engine.list_tasks(status=status_filter, limit=limit)})
        _, sess, actor, binding, claimed_epoch = require_leader_or_control_with_binding(r)
        body = await payload(r, V1TaskCreateInput)
        task = engine.create_task(
            actor=actor,
            objective=body.objective,
            task_kind=body.task_kind,
            idempotency_key=r.headers.get("idempotency-key"),
            context=body.context or "",
            acceptance_criteria=body.acceptance_criteria,
            repo_ref=body.repo_ref,
            base_sha=body.base_sha,
            verify_cmd_id=body.verify_cmd_id,
            lane=body.lane,
            preapproved_reviewer_model=body.preapproved_reviewer_model,
            preapproved_reviewer_effort=body.preapproved_reviewer_effort,
            max_auto_reworks=body.max_auto_reworks,
            in_scope_paths=body.in_scope_paths,
            out_of_scope_paths=body.out_of_scope_paths,
            leader_binding_id=_effective_leader_binding_id(sess, actor, binding),
            leader_epoch=claimed_epoch,
        )
        return JSONResponse(task, status_code=200 if task.get("creation_replayed") else 201)

    async def task_detail(r: Request):
        tid = r.path_params["task_id"]
        if r.method == "PATCH":
            _, session = require_control_auth(r)
            body = await payload(r, V1TaskPatchInput)
            return JSONResponse(engine.update_task(
                actor=session.role if session else "owner", task_id=tid,
                changes=body.model_dump(exclude_unset=True), revision=r.headers.get("x-task-revision"),
            ))
        require_verified_read_auth(r)
        task = engine.get_task(tid)
        attempts = engine.list_attempts(task_id=tid)
        session_ids = sorted({a["session_id"] for a in attempts if a.get("session_id")})
        sessions = []
        for sid in session_ids:
            s = dict(engine.get_session(sid))
            s.pop("session_token_hash", None)
            sessions.append(s)
        approvals = engine.list_approvals(task_id=tid)
        handoffs = engine.list_handoffs(task_id=tid)
        # Workbench paginates forward from the default first page; MCP defaults
        # to the latest page so the coordinator sees final receipts on long tasks.
        after_seq = integer(r, "after_seq", 0, 0, 2**63 - 1)
        events = engine.list_events(task_id=tid, after_seq=after_seq,
                                    latest=r.query_params.get("event_window") == "latest")
        return JSONResponse(
            {
                "task": task,
                "review": engine.review_constraints(task),
                "attempts": attempts,
                "sessions": sessions,
                "approvals": approvals,
                "handoffs": handoffs,
                "events": events,
            }
        )

    async def dispatch_endpoint(r: Request):
        _, sess, actor, binding, claimed_epoch = require_leader_or_control_with_binding(r)
        idem_key = r.headers.get("idempotency-key", "")
        if not idem_key or not idem_regex.fullmatch(idem_key):
            raise Problem(422, "dispatch 必须提供有效的 Idempotency-Key")
        body = await payload(r, V1DispatchInput)
        caller_id = _effective_leader_binding_id(sess, actor, binding)
        intent = DispatchIntent.from_request("execute", actor, caller_id, body.model_dump())
        replay = engine.recover_dispatch(
            dispatch_id=idem_key, intent=intent, actor=actor, leader_binding_id=caller_id, leader_epoch=claimed_epoch,
        )
        if replay:
            return JSONResponse(replay)
        await engine.refresh_for_dispatch(body.model)
        team_plan.check_selection(r, engine, orchestrator, body, "execute")
        target = engine.profiles.get(body.model)
        if target and target.pool == "deepseek" and body.workspace_path:
            if engine.get_task(body.task_id).get("repo_ref"):
                raise Problem(403, "仓库任务只能使用服务端为本次执行准备的工作区")
        active_desktop_fusion = getattr(r.app.state, "desktop_fusion", None) or desktop_fusion
        requested_ep = (body.client_entrypoint or "").strip()
        use_ds_desktop = bool(
            target is not None
            and target.pool == "deepseek"
            and active_desktop_fusion is not None
            and active_desktop_fusion.is_online("deepseek_harness")
            and requested_ep in ("", "deepseek_harness_desktop")
        )
        effective_client_ep = "deepseek_harness_desktop" if use_ds_desktop else body.client_entrypoint
        result = engine.dispatch_attempt(
            actor=actor,
            task_id=body.task_id,
            dispatch_id=idem_key,
            model=body.model,
            effort=body.effort,
            workspace_path=body.workspace_path,
            lease_seconds=body.lease_seconds,
            override_id=body.override_id,
            session_id=body.session_id,
            client_entrypoint=effective_client_ep,
            task_kind=body.selection.kind if body.selection else None,
            leader_binding_id=caller_id,
            http_intent=intent,
            leader_epoch=claimed_epoch,
        )
        if result["outcome"] == "ALREADY_ACCEPTED":
            return JSONResponse(result, status_code=200)

        attempt = result["attempt"]
        attempt_model = str(attempt.get("model_id") or "")
        prof = engine.profiles.get(attempt_model)
        is_deepseek = (prof is not None and prof.pool == "deepseek") or (
            effective_client_ep or ""
        ).strip().startswith("deepseek_harness_")
        active_dsh_adapter = getattr(r.app.state, "deepseek_adapter", None) or deepseek_adapter

        if is_deepseek and not use_ds_desktop and active_dsh_adapter is None:
            engine.fail_attempt(
                attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                reason="managed DeepSeek adapter unavailable", source="orchestrator",
            )
            raise Problem(503, "DeepSeek 派单需要启用受额度门禁管理的执行适配器")

        if is_deepseek:
            task = engine.get_task(body.task_id)
            prepared_wt_path: str | None = None
            wt_info: dict[str, Any] | None = None
            launch_started = False
            try:
                if orchestrator is not None:
                    wt_info = await asyncio.to_thread(
                        orchestrator.prepare_worktree_for_attempt,
                        task=task,
                        attempt=attempt,
                    )
                    if wt_info is not None:
                        attempt = wt_info["attempt"]
                        prepared_wt_path = wt_info["worktree_path"]
                        result["attempt"] = attempt
                        result["worktree"] = {
                            "worktree_path": wt_info["worktree_path"],
                            "base_sha": wt_info["base_sha"],
                            "detached": wt_info["detached"],
                            "clean": wt_info["clean"],
                        }

                resolved_workspace = str(
                    attempt.get("workspace_path")
                    or body.workspace_path
                    or task.get("workspace_path")
                    or ""
                ).strip()
                if not resolved_workspace and task.get("repo_ref"):
                    repo_ref_str = str(task.get("repo_ref") or "").strip()
                    if orchestrator is not None:
                        mapped_repo = orchestrator.resolve_repo_path(repo_ref_str)
                        if mapped_repo:
                            resolved_workspace = str(mapped_repo)
                    if not resolved_workspace:
                        try:
                            repo_path = Path(repo_ref_str)
                            if repo_path.is_absolute() and repo_path.is_dir():
                                resolved_workspace = str(repo_path)
                        except OSError:
                            pass
                if not resolved_workspace:
                    engine.fail_attempt(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason="deepseek dispatch requires an explicit authorized workspace_path or isolated worktree",
                        source="deepseek_adapter",
                    )
                    return JSONResponse(
                        {
                            "code": "WORKSPACE_REQUIRED",
                            "detail": "DeepSeek 派单必须提供显式授权工作区或隔离 worktree，禁止回退到 hub 当前目录",
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                        },
                        status_code=422,
                    )
                is_readonly_task = not str(task.get("verify_cmd_id") or "").strip()
                has_isolated_write_ws = bool(
                    not is_readonly_task and prepared_wt_path and wt_info is not None and str(task.get("base_sha") or "").strip()
                )
                criteria_lines = "\n".join(f"- {c}" for c in (task.get("acceptance_criteria") or []))
                prompt = f"[{task['task_id']}/{attempt['attempt_id']}/{attempt['dispatch_id']}] {task.get('objective') or ''}".strip()
                if has_isolated_write_ws:
                    prompt = (
                        f"{prompt}\n上下文：{task.get('context') or ''}\n验收标准：\n{criteria_lines}"
                    ).strip()
                    feedback = engine.rework_feedback(task["task_id"], attempt["attempt_id"])
                    if feedback:
                        prompt += "\n\nIndependent QA findings for the previous candidate:\n" + json.dumps(
                            feedback, ensure_ascii=False,
                        )
                entrypoint = (effective_client_ep or "").strip() or "deepseek_harness_headless"
                resolved_effort = (
                    body.effort
                    if entrypoint == "deepseek_harness_webhook"
                    else (attempt.get("effort") or body.effort or "low")
                )
                perm_mode = "workspace-write" if has_isolated_write_ws else "read-only"
                dsh_timeout = 600.0 if has_isolated_write_ws else 120.0
                if has_isolated_write_ws:
                    engine.ensure_codex_write_lease(
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        minimum_seconds=dsh_timeout + 300.0,
                    )

                if use_ds_desktop and active_desktop_fusion is not None:
                    blocked_gate, resv_id, claim_rcpt = await asyncio.to_thread(
                        _reserve_deepseek_desktop_budget,
                        adapter=active_dsh_adapter,
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        model_id=attempt["model_id"],
                        effort=str(resolved_effort or "low"),
                        workspace_path=resolved_workspace,
                        permission_preset=perm_mode,
                        override_id=body.override_id,
                    )
                    if blocked_gate is not None:
                        if prepared_wt_path and orchestrator is not None:
                            await asyncio.to_thread(
                                orchestrator.cleanup_attempt_worktree,
                                repo_ref=str(task.get("repo_ref") or ""),
                                worktree_path=prepared_wt_path,
                            )
                        gate_code = str(blocked_gate.get("code") or "QUOTA_UNKNOWN")
                        gate_reason = str(blocked_gate.get("reason") or "DeepSeek desktop gate blocked launch")
                        engine.fail_attempt(
                            attempt_id=attempt["attempt_id"],
                            dispatch_id=attempt["dispatch_id"],
                            reason=f"deepseek gate blocked: {gate_code}: {gate_reason}",
                            source="deepseek_adapter",
                        )
                        status_code = (
                            403
                            if gate_code in ("TARGET_DISABLED", "APPROVAL_REQUIRED", "CONFIG_INVALID", "AUTH_FAILED", "EXECUTION_ADMISSION_REQUIRED")
                            else 409
                        )
                        return JSONResponse(
                            {
                                "code": gate_code,
                                "detail": gate_reason,
                                "attempt": engine.get_attempt(attempt["attempt_id"]),
                                "deepseek_dispatch": {"outcome": "GATE_BLOCKED", "gate": blocked_gate},
                            },
                            status_code=status_code,
                        )
                    job = active_desktop_fusion.enqueue_job(
                        client_app="deepseek_harness",
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        mode="write" if has_isolated_write_ws else "readonly",
                        title=f"[MeowAI] {str(task.get('objective') or task['task_id'])[:64]}",
                        prompt=prompt,
                        worktree_path=resolved_workspace,
                        model_id=attempt["model_id"],
                        effort=str(resolved_effort or "low"),
                        permission_preset=perm_mode,
                        timeout_ms=int(dsh_timeout * 1000),
                        repo_ref=str(task.get("repo_ref") or ""),
                        repo_path=str(wt_info["repo_path"]) if wt_info is not None else "",
                        base_sha=str(wt_info["base_sha"]) if wt_info is not None else str(task.get("base_sha") or ""),
                        reservation_id=resv_id,
                        claim_receipt=claim_rcpt,
                        override_id=body.override_id,
                    )
                    launch_started = True
                    result["attempt"] = engine.get_attempt(attempt["attempt_id"])
                    result["deepseek_dispatch"] = {
                        "outcome": "ACCEPTED_DESKTOP_FUSION",
                        "dispatched": True,
                        "entrypoint": "deepseek_harness_desktop",
                        "desktop_binding_id": job["target_binding_id"],
                        "task_id": task["task_id"],
                        "attempt_id": attempt["attempt_id"],
                        "dispatch_id": attempt["dispatch_id"],
                    }
                    return JSONResponse(result, status_code=201)

                launch_started = True
                dsh_res = await asyncio.to_thread(
                    active_dsh_adapter.trigger_attempt,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    prompt=prompt,
                    workspace_path=resolved_workspace,
                    entrypoint=entrypoint,
                    model_id=attempt["model_id"],
                    effort=resolved_effort,
                    resume_session_id=(body.conversation_id or ""),
                    session_token=body.session_token,
                    permission_mode=perm_mode,
                    override_id=body.override_id,
                    timeout_seconds=dsh_timeout,
                )

                outcome = str(dsh_res.get("outcome") or "")
                if outcome == "GATE_BLOCKED":
                    if prepared_wt_path and orchestrator is not None:
                        await asyncio.to_thread(
                            orchestrator.cleanup_attempt_worktree,
                            repo_ref=str(task.get("repo_ref") or ""),
                            worktree_path=prepared_wt_path,
                        )
                    gate_info = dsh_res.get("gate") or {}
                    gate_code = str(gate_info.get("code") or "QUOTA_UNKNOWN")
                    gate_reason = str(gate_info.get("reason") or "DeepSeek gate blocked launch")
                    engine.fail_attempt(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason=f"deepseek gate blocked: {gate_code}: {gate_reason}",
                        source="deepseek_adapter",
                    )
                    status_code = (
                        403
                        if gate_code in ("TARGET_DISABLED", "APPROVAL_REQUIRED", "CONFIG_INVALID", "AUTH_FAILED", "EXECUTION_ADMISSION_REQUIRED")
                        else 409
                    )
                    return JSONResponse(
                        {
                            "code": gate_code,
                            "detail": gate_reason,
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                            "deepseek_dispatch": dsh_res,
                        },
                        status_code=status_code,
                    )

                report_id = f"dsh-{attempt['attempt_id']}-{attempt['dispatch_id']}"
                if outcome == "COMPLETED":
                    baseline_sha = str(
                        (result.get("worktree") or {}).get("base_sha")
                        or task.get("base_sha")
                        or ""
                    ).strip()
                    cand_sha = _is_hex_sha(dsh_res.get("delivered_commit_sha"))
                    if cand_sha and cand_sha.lower() != baseline_sha.lower():
                        delivered_sha = cand_sha
                    elif prepared_wt_path:
                        wt_head = await asyncio.to_thread(_read_worktree_head_sha, prepared_wt_path)
                        delivered_sha = (
                            wt_head
                            if (wt_head and wt_head.lower() != baseline_sha.lower())
                            else ""
                        )
                    else:
                        delivered_sha = ""

                    stop_ev = (dsh_res.get("stop_confirmation") or {}).get("evidence_ref") or f"dsh://{attempt['attempt_id']}"
                    dsh_payload = {
                        "entrypoint": entrypoint,
                        "external_session_id": dsh_res.get("external_session_id") or "",
                        "exit_code": dsh_res.get("exit_code", 0),
                        "budget_state": dsh_res.get("budget_state") or "",
                        "final_message": dsh_res.get("final_message") or "",
                    }
                    submitted_res = None
                    no_write_changes = False
                    if delivered_sha:
                        submitted_res = engine.receive_client_report(
                            task_id=task["task_id"],
                            attempt_id=attempt["attempt_id"],
                            dispatch_id=attempt["dispatch_id"],
                            report_id=report_id,
                            event_type="SUBMITTED",
                            payload=dsh_payload,
                            commit_sha=delivered_sha,
                            evidence_ref=str(stop_ev),
                            source="deepseek_adapter",
                        )
                    elif has_isolated_write_ws and orchestrator is not None and wt_info is not None and prepared_wt_path:
                        try:
                            submitted_res = await asyncio.to_thread(
                                engine.submit_deepseek_worktree,
                                task_id=task["task_id"],
                                attempt_id=attempt["attempt_id"],
                                dispatch_id=attempt["dispatch_id"],
                                report_id=report_id,
                                submit_fn=lambda: orchestrator.worktree_manager.submit_attempt_worktree(
                                    repo_path=wt_info["repo_path"],
                                    worktree_path=prepared_wt_path,
                                    base_sha=wt_info["base_sha"],
                                ),
                                payload=dsh_payload,
                                evidence_ref=str(stop_ev),
                            )
                        except WorktreeError as exc:
                            if exc.code in ("NO_CHANGES", "NO_CANDIDATE_CHANGES"):
                                no_write_changes = True
                            else:
                                raise
                    if submitted_res is not None:
                        result["report"] = submitted_res
                        active_sched = getattr(r.app.state, "v1_scheduler", None) or scheduler
                        if submitted_res.get("outcome") == "RECORDED" and orchestrator is not None and (
                            active_sched is None or not active_sched.is_running
                        ):
                            await asyncio.to_thread(
                                orchestrator.auto_verify_on_submitted,
                                task_id=task["task_id"],
                                attempt_id=attempt["attempt_id"],
                                report_result={"status": submitted_res["outcome"], "attempt": submitted_res["attempt"]},
                                event_type="SUBMITTED",
                            )
                    elif no_write_changes:
                        result["report"] = engine.receive_client_report(
                            task_id=task["task_id"],
                            attempt_id=attempt["attempt_id"],
                            dispatch_id=attempt["dispatch_id"],
                            report_id=report_id,
                            event_type="FAILED",
                            payload={
                                **dsh_payload,
                                "reason": "no_candidate_changes",
                                "execution_status": "completed_no_changes",
                            },
                            evidence_ref=str(stop_ev),
                            source="deepseek_adapter",
                        )
                    else:
                        result["report"] = engine.receive_client_report(
                            task_id=task["task_id"],
                            attempt_id=attempt["attempt_id"],
                            dispatch_id=attempt["dispatch_id"],
                            report_id=report_id,
                            event_type="PROGRESS",
                            payload={
                                **dsh_payload,
                                "execution_status": "completed_no_commit",
                            },
                            source="deepseek_adapter",
                        )
                        engine.release_readonly_attempt(
                            attempt_id=attempt["attempt_id"],
                            dispatch_id=attempt["dispatch_id"],
                            evidence_ref=str(stop_ev),
                            source="deepseek_harness_adapter",
                        )
                elif outcome in ("TRIGGERED_WEBHOOK", "UNCERTAIN", "SUPPRESSED_DUPLICATE"):
                    engine.hold_uncertain_dispatch(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        source="deepseek_adapter",
                    )
                else:
                    if outcome == "FAILED_NOT_STARTED" and prepared_wt_path and orchestrator is not None:
                        await asyncio.to_thread(
                            orchestrator.cleanup_attempt_worktree,
                            repo_ref=str(task.get("repo_ref") or ""),
                            worktree_path=prepared_wt_path,
                        )
                    fail_detail = str(
                        (dsh_res.get("launch") or {}).get("detail")
                        or f"deepseek launch outcome={outcome} exit_code={dsh_res.get('exit_code')}"
                    )
                    result["report"] = engine.receive_client_report(
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        report_id=report_id,
                        event_type="FAILED",
                        payload={
                            "entrypoint": entrypoint,
                            "outcome": outcome,
                            "exit_code": dsh_res.get("exit_code"),
                            "reason": fail_detail,
                        },
                        source="deepseek_adapter",
                    )

                result["attempt"] = engine.get_attempt(attempt["attempt_id"])
                result["deepseek_dispatch"] = {
                    "task_id": task["task_id"],
                    "attempt_id": attempt["attempt_id"],
                    "dispatch_id": attempt["dispatch_id"],
                    **dsh_res,
                }
                return JSONResponse(result, status_code=201)
            except (Exception, asyncio.CancelledError) as exc:
                if launch_started:
                    engine.hold_uncertain_dispatch(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        source="deepseek_adapter",
                    )
                    raise
                if prepared_wt_path and orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                engine.fail_attempt(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"deepseek dispatch failed: {exc}",
                    source="deepseek_adapter",
                )
                raise

        is_codex = (prof is not None and prof.pool == "work_codex") or (
            body.client_entrypoint or ""
        ).strip() == "codex_cli_exec"
        active_codex_adapter = getattr(r.app.state, "codex_adapter", None) or codex_adapter

        if is_codex and active_codex_adapter is None:
            engine.fail_attempt(
                attempt_id=attempt["attempt_id"],
                dispatch_id=attempt["dispatch_id"],
                reason="managed Codex CLI adapter unavailable",
                source="orchestrator",
            )
            raise Problem(503, "Codex 派单需要启用受额度门禁管理的 CodexCliAdapter")

        if is_codex:
            task = engine.get_task(body.task_id)
            prepared_wt_path = None
            launch_started = False
            try:
                if orchestrator is not None:
                    wt_info = await asyncio.to_thread(
                        orchestrator.prepare_worktree_for_attempt,
                        task=task,
                        attempt=attempt,
                    )
                    if wt_info is not None:
                        attempt = wt_info["attempt"]
                        prepared_wt_path = wt_info["worktree_path"]
                        result["attempt"] = attempt
                        result["worktree"] = {
                            "worktree_path": wt_info["worktree_path"],
                            "base_sha": wt_info["base_sha"],
                            "detached": wt_info["detached"],
                            "clean": wt_info["clean"],
                        }

                resolved_workspace = str(
                    attempt.get("workspace_path")
                    or body.workspace_path
                    or task.get("workspace_path")
                    or ""
                ).strip()
                if not resolved_workspace and task.get("repo_ref"):
                    repo_ref_str = str(task.get("repo_ref") or "").strip()
                    if orchestrator is not None:
                        mapped_repo = orchestrator.resolve_repo_path(repo_ref_str)
                        if mapped_repo:
                            resolved_workspace = str(mapped_repo)
                    if not resolved_workspace:
                        try:
                            repo_path = Path(repo_ref_str)
                            if repo_path.is_absolute() and repo_path.is_dir():
                                resolved_workspace = str(repo_path)
                        except OSError:
                            pass
                if not resolved_workspace:
                    engine.fail_attempt(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason="codex dispatch requires an explicit authorized workspace_path or isolated worktree",
                        source="codex_cli_adapter",
                    )
                    return JSONResponse(
                        {
                            "code": "WORKSPACE_REQUIRED",
                            "detail": "Codex 派单必须提供显式授权工作区或隔离 worktree，禁止回退到 hub 当前目录",
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                        },
                        status_code=422,
                    )

                criteria_lines = "\n".join(f"- {c}" for c in (task.get("acceptance_criteria") or []))
                prompt = (
                    f"[{task['task_id']}/{attempt['attempt_id']}/{attempt['dispatch_id']}] "
                    f"{task.get('objective') or ''}\n"
                    f"上下文：{task.get('context') or ''}\n"
                    f"验收标准：\n{criteria_lines}"
                ).strip()
                entrypoint = (body.client_entrypoint or "").strip() or "codex_cli_exec"
                resolved_effort = str(attempt.get("effort") or body.effort or "medium").strip().lower()

                pre_gate = await asyncio.to_thread(
                    active_codex_adapter.check_quota_gate,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    allow_v1_override_id=body.override_id,
                    require_attempt=True,
                    requested_model=attempt["model_id"],
                    requested_effort=resolved_effort,
                )
                if not pre_gate.get("allowed"):
                    if prepared_wt_path and orchestrator is not None:
                        await asyncio.to_thread(
                            orchestrator.cleanup_attempt_worktree,
                            repo_ref=str(task.get("repo_ref") or ""),
                            worktree_path=prepared_wt_path,
                        )
                    gate_code = str(pre_gate.get("code") or "QUOTA_UNKNOWN")
                    gate_reason = str(pre_gate.get("reason") or "Codex gate blocked launch")
                    engine.fail_attempt(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason=f"codex gate blocked: {gate_code}: {gate_reason}",
                        source="codex_cli_adapter",
                    )
                    status_code = (
                        403
                        if gate_code in ("TARGET_DISABLED", "APPROVAL_REQUIRED", "CONFIG_INVALID", "AUTH_FAILED", "EXECUTION_ADMISSION_REQUIRED")
                        else 409
                    )
                    return JSONResponse(
                        {
                            "code": gate_code,
                            "detail": gate_reason,
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                            "codex_dispatch": {"outcome": "GATE_BLOCKED", "gate": pre_gate},
                        },
                        status_code=status_code,
                    )

                tid_bg = task["task_id"]
                aid_bg = attempt["attempt_id"]
                did_bg = attempt["dispatch_id"]
                model_bg = attempt["model_id"]
                override_bg = body.override_id
                wt_bg = prepared_wt_path
                repo_bg = str(task.get("repo_ref") or "")
                is_readonly_task = not str(task.get("verify_cmd_id") or "").strip()
                has_isolated_write_ws = bool(
                    not is_readonly_task and wt_bg and str(task.get("base_sha") or "").strip()
                )
                if has_isolated_write_ws:
                    feedback = engine.rework_feedback(tid_bg, aid_bg)
                    if feedback:
                        prompt += "\n\nIndependent QA findings for the previous candidate:\n" + json.dumps(
                            feedback, ensure_ascii=False,
                        )
                sandbox_bg = "workspace-write" if has_isolated_write_ws else "read-only"
                timeout_bg = 900.0 if has_isolated_write_ws else 600.0
                if has_isolated_write_ws:
                    engine.ensure_codex_write_lease(
                        task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, minimum_seconds=timeout_bg + 300.0,
                    )

                def _submit_codex_worktree() -> str:
                    if not has_isolated_write_ws:
                        raise WorktreeError("WORKTREE_REQUIRED", "Codex submission requires a managed worktree")
                    return orchestrator.worktree_manager.submit_attempt_worktree(
                        repo_path=wt_info["repo_path"], worktree_path=wt_bg, base_sha=wt_info["base_sha"],
                    )

                async def _run_codex_background() -> None:
                    try:
                        codex_res = await asyncio.to_thread(
                            active_codex_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=prompt,
                            workspace_path=resolved_workspace,
                            entrypoint=entrypoint,
                            model_id=model_bg,
                            effort=resolved_effort,
                            override_id=override_bg,
                            sandbox_mode=sandbox_bg,
                            timeout_seconds=timeout_bg,
                        )
                        outcome = str(codex_res.get("outcome") or "")
                        report_id = f"codex-{aid_bg}"
                        if outcome == "GATE_BLOCKED":
                            if wt_bg and orchestrator is not None:
                                await asyncio.to_thread(
                                    orchestrator.cleanup_attempt_worktree,
                                    repo_ref=repo_bg,
                                    worktree_path=wt_bg,
                                )
                            gate_info = codex_res.get("gate") or {}
                            engine.fail_attempt(
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                reason=f"codex gate blocked: {gate_info.get('code')}: {gate_info.get('reason')}",
                                source="codex_cli_adapter",
                            )
                        elif outcome == "COMPLETED":
                            stop_ev = (codex_res.get("stop_confirmation") or {}).get("evidence_ref") or f"codex-exit://{aid_bg}"
                            completion = {
                                "entrypoint": entrypoint,
                                "thread_id": codex_res.get("thread_id") or "",
                                "exit_code": codex_res.get("exit_code", 0),
                                "final_message": codex_res.get("final_message") or "",
                                "param_verification": codex_res.get("param_verification") or "",
                                "param_evidence": codex_res.get("param_evidence") or {},
                            }
                            report_scope = dict(
                                task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, report_id=report_id,
                                evidence_ref=str(stop_ev),
                            )
                            if is_readonly_task:
                                engine.receive_client_report(
                                    **report_scope, event_type="PROGRESS", source="codex_cli_adapter",
                                    payload={**completion, "execution_status": "completed_readonly"},
                                )
                                engine.release_readonly_attempt(
                                    attempt_id=aid_bg,
                                    dispatch_id=did_bg,
                                    evidence_ref=str(stop_ev),
                                    source="codex_cli_adapter",
                                )
                            else:
                                try:
                                    submitted = await asyncio.to_thread(
                                        engine.submit_codex_worktree,
                                        **report_scope, submit_fn=_submit_codex_worktree, payload=completion,
                                    )
                                except (EngineError, WorktreeError, OSError, subprocess.TimeoutExpired) as exc:
                                    if isinstance(exc, EngineError) and exc.code == "INVALID_STATE":
                                        return
                                    engine.receive_client_report(
                                        **report_scope, event_type="FAILED", source="codex_cli_adapter",
                                        payload={**completion, "reason": str(exc)[:500]},
                                    )
                                else:
                                    active_sched = getattr(r.app.state, "v1_scheduler", None) or scheduler
                                    if submitted["outcome"] == "RECORDED" and (
                                        active_sched is None or not active_sched.is_running
                                    ):
                                        await asyncio.to_thread(
                                            orchestrator.auto_verify_on_submitted,
                                            task_id=tid_bg, attempt_id=aid_bg,
                                            report_result={"status": submitted["outcome"], "attempt": submitted["attempt"]},
                                            event_type="SUBMITTED",
                                        )
                        elif outcome in ("UNCERTAIN", "SUPPRESSED_DUPLICATE"):
                            engine.hold_uncertain_dispatch(
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                source="codex_cli_adapter",
                            )
                        else:
                            fail_detail = str(
                                (codex_res.get("launch") or {}).get("detail")
                                or f"codex launch outcome={outcome} exit_code={codex_res.get('exit_code')}"
                            )
                            engine.receive_client_report(
                                task_id=tid_bg,
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                report_id=report_id,
                                event_type="FAILED",
                                payload={
                                    "entrypoint": entrypoint,
                                    "outcome": outcome,
                                    "exit_code": codex_res.get("exit_code"),
                                    "reason": fail_detail,
                                },
                                source="codex_cli_adapter",
                            )
                    except (Exception, asyncio.CancelledError):
                        try:
                            engine.hold_uncertain_dispatch(
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                source="codex_cli_adapter",
                            )
                        except Exception:
                            pass

                bg_tasks = getattr(r.app.state, "codex_bg_tasks", None)
                if bg_tasks is None:
                    bg_tasks = set()
                    r.app.state.codex_bg_tasks = bg_tasks
                launch_started = True
                bg_task = asyncio.create_task(_run_codex_background())
                bg_tasks.add(bg_task)
                bg_task.add_done_callback(bg_tasks.discard)

                result["attempt"] = engine.get_attempt(aid_bg)
                result["codex_dispatch"] = {
                    "outcome": "ACCEPTED_ASYNC",
                    "dispatched": True,
                    "entrypoint": entrypoint,
                    "task_id": tid_bg,
                    "attempt_id": aid_bg,
                    "dispatch_id": did_bg,
                }
                return JSONResponse(result, status_code=201)
            except (Exception, asyncio.CancelledError) as exc:
                if launch_started:
                    engine.hold_uncertain_dispatch(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        source="codex_cli_adapter",
                    )
                    raise
                if prepared_wt_path and orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                engine.fail_attempt(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"codex dispatch failed: {exc}",
                    source="codex_cli_adapter",
                )
                raise

        if orchestrator is not None:
            task = engine.get_task(body.task_id)
            attempt = result["attempt"]
            prepared_wt_path: str | None = None
            try:
                wt_info = await asyncio.to_thread(
                    orchestrator.prepare_worktree_for_attempt,
                    task=task,
                    attempt=attempt,
                )
                if wt_info is not None:
                    attempt = wt_info["attempt"]
                    prepared_wt_path = wt_info["worktree_path"]
                    result["attempt"] = attempt
                    result["worktree"] = {
                        "worktree_path": wt_info["worktree_path"],
                        "base_sha": wt_info["base_sha"],
                        "detached": wt_info["detached"],
                        "clean": wt_info["clean"],
                    }

                bridge_info = await orchestrator.forward_dispatch_to_bridge(
                    task=task,
                    attempt=attempt,
                    conversation_id=body.conversation_id,
                    session_id=body.session_id,
                )
                if bridge_info is not None:
                    result["attempt"] = engine.get_attempt(attempt["attempt_id"])
                    result["bridge_dispatch"] = bridge_info
            except Exception as exc:
                if isinstance(exc, EngineError) and exc.code in ("DISPATCH_UNCERTAIN", "BRIDGE_UNAVAILABLE"):
                    engine.hold_uncertain_dispatch(attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                                                   source="orchestrator")
                    raise
                if prepared_wt_path:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                engine.fail_attempt(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"dispatch wiring failed: {exc}",
                    source="orchestrator",
                )
                raise

        return JSONResponse(result, status_code=201)

    async def qa_dispatch_endpoint(r: Request):
        _, sess, actor, binding, claimed_epoch = require_leader_or_control_with_binding(r)
        idem_key = r.headers.get("idempotency-key", "")
        if not idem_key or not idem_regex.fullmatch(idem_key):
            raise Problem(422, "qa dispatch 必须提供有效的 Idempotency-Key")
        body = await payload(r, V1QaDispatchInput)
        caller_id = _effective_leader_binding_id(sess, actor, binding)
        intent = DispatchIntent.from_request("qa", actor, caller_id, body.model_dump())
        replay = engine.recover_dispatch(
            dispatch_id=idem_key, intent=intent, actor=actor, leader_binding_id=caller_id, leader_epoch=claimed_epoch,
        )
        if replay:
            return JSONResponse(replay)
        await engine.refresh_for_dispatch(body.model)
        team_plan.check_selection(r, engine, orchestrator, body, "qa")

        # Pre-check headless runner availability BEFORE creating an attempt, occupying a slot, or consuming override!
        pre_qa_profile = engine.profiles.get(body.model)
        pre_is_codex_qa = (
            pre_qa_profile is not None and pre_qa_profile.pool == "work_codex"
        ) or (body.client_entrypoint or "").strip() == "codex_cli_exec"
        pre_is_deepseek_qa = (
            pre_qa_profile is not None and pre_qa_profile.pool == "deepseek"
        ) or (body.client_entrypoint or "").strip() in ("deepseek_harness_headless", "deepseek_harness_desktop")
        active_codex_adapter = getattr(r.app.state, "codex_adapter", None) or codex_adapter
        active_dsh_adapter = getattr(r.app.state, "deepseek_adapter", None) or deepseek_adapter
        active_desktop_fusion = getattr(r.app.state, "desktop_fusion", None) or desktop_fusion
        req_qa_ep = (body.client_entrypoint or "").strip()
        use_ds_desktop_qa = bool(
            pre_is_deepseek_qa
            and active_desktop_fusion is not None
            and active_desktop_fusion.is_online("deepseek_harness")
            and req_qa_ep in ("", "deepseek_harness_desktop")
        )
        if pre_is_codex_qa and (
            active_codex_adapter is None
            or getattr(active_codex_adapter, "_runner", None) is None
            or not getattr(active_codex_adapter, "codex_exe", "")
        ):
            raise Problem(503, "Codex 独立复核需要启用已就绪的 CodexCliAdapter 与本机 codex 可执行文件")
        if pre_is_deepseek_qa and not use_ds_desktop_qa and (active_dsh_adapter is None or not active_dsh_adapter.is_headless_ready()):
            raise Problem(503, "DeepSeek 独立复核需要 DeepSeek 桌面原生插件在线或启用已核验账户的 Headless 执行器")

        effective_qa_lease = (
            max(float(body.lease_seconds), 900.0)
            if (pre_is_codex_qa or pre_is_deepseek_qa)
            else float(body.lease_seconds)
        )
        result = engine.dispatch_qa_review(
            actor=actor,
            task_id=body.task_id,
            dispatch_id=idem_key,
            target_commit_sha=body.target_commit_sha,
            model=body.model,
            effort=body.effort,
            workspace_path=body.workspace_path,
            lease_seconds=effective_qa_lease,
            override_id=body.override_id,
            session_id=body.session_id,
            conversation_id=body.conversation_id,
            client_entrypoint="deepseek_harness_desktop" if use_ds_desktop_qa else req_qa_ep,
            leader_binding_id=caller_id,
            http_intent=intent,
            leader_epoch=claimed_epoch,
        )
        if result["outcome"] == "ALREADY_ACCEPTED":
            return JSONResponse(result, status_code=200)

        qa_attempt = result["attempt"]
        qa_profile = engine.profiles.get(str(qa_attempt.get("model_id") or body.model))
        is_codex_qa = (
            qa_profile is not None and qa_profile.pool == "work_codex"
        ) or (body.client_entrypoint or "").strip() == "codex_cli_exec"
        is_deepseek_qa = (
            qa_profile is not None and qa_profile.pool == "deepseek"
        ) or (body.client_entrypoint or "").strip() == "deepseek_harness_headless"

        if is_deepseek_qa:
            task = engine.get_task(body.task_id)
            attempt = qa_attempt
            target_sha = str(result.get("target_commit_sha") or "")
            prepared_wt_path = None
            launch_started = False
            try:
                if orchestrator is not None:
                    wt_info = await asyncio.to_thread(
                        orchestrator.prepare_worktree_for_attempt,
                        task=task,
                        attempt=attempt,
                        checkout_sha=target_sha,
                    )
                    if wt_info is not None:
                        attempt = wt_info["attempt"]
                        prepared_wt_path = wt_info["worktree_path"]
                        result["attempt"] = attempt
                        result["worktree"] = {
                            "worktree_path": wt_info["worktree_path"],
                            "base_sha": wt_info["base_sha"],
                            "detached": wt_info["detached"],
                            "clean": wt_info["clean"],
                            "read_only_qa": True,
                        }

                resolved_workspace = str(
                    attempt.get("workspace_path")
                    or body.workspace_path
                    or task.get("workspace_path")
                    or ""
                ).strip()
                if not resolved_workspace and task.get("repo_ref"):
                    repo_ref_str = str(task.get("repo_ref") or "").strip()
                    if orchestrator is not None:
                        mapped_repo = orchestrator.resolve_repo_path(repo_ref_str)
                        if mapped_repo:
                            resolved_workspace = str(mapped_repo)
                    if not resolved_workspace:
                        try:
                            repo_path = Path(repo_ref_str)
                            if repo_path.is_absolute() and repo_path.is_dir():
                                resolved_workspace = str(repo_path)
                        except OSError:
                            pass
                if not resolved_workspace:
                    engine.pause_qa_review(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason="deepseek QA dispatch requires an explicit authorized workspace_path or isolated worktree",
                        source="deepseek_adapter",
                    )
                    return JSONResponse(
                        {
                            "code": "WORKSPACE_REQUIRED",
                            "detail": "DeepSeek 独立复核必须提供显式授权工作区或隔离 worktree",
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                        },
                        status_code=422,
                    )

                if use_ds_desktop_qa and active_desktop_fusion is not None:
                    blocked_gate, qa_resv_id, qa_claim_rcpt = await asyncio.to_thread(
                        _reserve_deepseek_desktop_budget,
                        adapter=active_dsh_adapter,
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        model_id=attempt["model_id"],
                        effort=str(attempt.get("effort") or body.effort or "medium").strip().lower(),
                        workspace_path=resolved_workspace,
                        permission_preset="read-only",
                        override_id=body.override_id,
                    )
                    pre_gate = {"allowed": True} if blocked_gate is None else blocked_gate
                else:
                    pre_gate = await asyncio.to_thread(
                        active_dsh_adapter.check_cash_pool_gate,
                        task_id=task["task_id"],
                        execution_id=attempt["dispatch_id"],
                        attempt_id=attempt["attempt_id"],
                        allow_v1_override_id=body.override_id,
                    )
                if not pre_gate.get("allowed"):
                    if prepared_wt_path and orchestrator is not None:
                        await asyncio.to_thread(
                            orchestrator.cleanup_attempt_worktree,
                            repo_ref=str(task.get("repo_ref") or ""),
                            worktree_path=prepared_wt_path,
                        )
                    gate_code = str(pre_gate.get("code") or "QUOTA_UNKNOWN")
                    gate_reason = str(pre_gate.get("reason") or "DeepSeek QA gate blocked launch")
                    engine.pause_qa_review(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason=f"deepseek QA gate blocked: {gate_code}: {gate_reason}",
                        source="deepseek_adapter",
                    )
                    status_code = (
                        403
                        if gate_code in ("TARGET_DISABLED", "APPROVAL_REQUIRED", "CONFIG_INVALID", "AUTH_FAILED", "EXECUTION_ADMISSION_REQUIRED")
                        else 409
                    )
                    return JSONResponse(
                        {
                            "code": gate_code,
                            "detail": gate_reason,
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                            "deepseek_dispatch": {"outcome": "GATE_BLOCKED", "gate": pre_gate},
                        },
                        status_code=status_code,
                    )

                criteria_lines = "\n".join(f"- {c}" for c in (task.get("acceptance_criteria") or []))
                prompt = (
                    f"[QA_READONLY {task['task_id']}/{attempt['attempt_id']}/{attempt['dispatch_id']}] "
                    f"请对目标提交 {target_sha or '(未指定)'} 执行只读独立复核：{task.get('objective') or ''}\n"
                    f"上下文：{task.get('context') or ''}\n"
                    f"验收标准：\n{criteria_lines}"
                ).strip()
                resolved_effort = str(attempt.get("effort") or body.effort or "medium").strip().lower()
                if use_ds_desktop_qa and active_desktop_fusion is not None:
                    verdict_example = json.dumps({"verdict": "PASS", "checked_sha": target_sha, "findings": []})
                    qa_prompt = (
                        f"{prompt}\n\nEnd your final message with one fenced JSON verdict. "
                        "Use PASS only if the checkout matches the target SHA and the candidate passes review. "
                        "Use FAIL for defects in that candidate and include at least one concrete finding. "
                        "If the SHA cannot be verified or review is inconclusive, omit the verdict block. "
                        "Set checked_sha to the full SHA you actually reviewed. Use only these fields:\n"
                        f"```json\n{verdict_example}\n```"
                    )
                    job = active_desktop_fusion.enqueue_job(
                        client_app="deepseek_harness",
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        mode="qa_readonly",
                        title=f"[MeowAI QA] {str(task.get('objective') or task['task_id'])[:64]}",
                        prompt=qa_prompt,
                        worktree_path=resolved_workspace,
                        model_id=attempt["model_id"],
                        effort=resolved_effort,
                        permission_preset="read-only",
                        timeout_ms=600_000,
                        repo_ref=str(task.get("repo_ref") or ""),
                        target_commit_sha=target_sha,
                        reservation_id=qa_resv_id,
                        claim_receipt=qa_claim_rcpt,
                        override_id=body.override_id,
                    )
                    launch_started = True
                    result["attempt"] = engine.get_attempt(attempt["attempt_id"])
                    result["deepseek_dispatch"] = {
                        "outcome": "ACCEPTED_DESKTOP_FUSION",
                        "dispatched": True,
                        "entrypoint": "deepseek_harness_desktop",
                        "desktop_binding_id": job["target_binding_id"],
                        "task_id": task["task_id"],
                        "attempt_id": attempt["attempt_id"],
                        "dispatch_id": attempt["dispatch_id"],
                    }
                    return JSONResponse(result, status_code=201)
                tid_bg = task["task_id"]
                aid_bg = attempt["attempt_id"]
                did_bg = attempt["dispatch_id"]
                model_bg = attempt["model_id"]
                override_bg = body.override_id
                wt_bg = prepared_wt_path
                repo_bg = str(task.get("repo_ref") or "")

                async def _run_deepseek_qa_background() -> None:
                    try:
                        verdict_example = json.dumps({"verdict": "PASS", "checked_sha": target_sha, "findings": []})
                        dsh_res = await asyncio.to_thread(
                            active_dsh_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=(
                                f"{prompt}\n\nEnd your final message with one fenced JSON verdict. "
                                "Use PASS only if the checkout matches the target SHA and the candidate passes review. "
                                "Use FAIL for defects in that candidate and include at least one concrete finding. "
                                "If the SHA cannot be verified or review is inconclusive, omit the verdict block. "
                                "Set checked_sha to the full SHA you actually reviewed. Use only these fields:\n"
                                f"```json\n{verdict_example}\n```"
                            ),
                            workspace_path=resolved_workspace,
                            entrypoint="deepseek_harness_headless",
                            model_id=model_bg,
                            effort=resolved_effort,
                            permission_mode="read-only",
                            override_id=override_bg,
                            timeout_seconds=600.0,
                        )
                        outcome = str(dsh_res.get("outcome") or "")
                        report_id = f"dsh-qa-{aid_bg}"
                        if outcome == "COMPLETED":
                            stop_ev = (dsh_res.get("stop_confirmation") or {}).get("evidence_ref") or f"dsh-exit://{aid_bg}"
                            try:
                                if dsh_res.get("final_message_truncated"):
                                    raise ValueError("DeepSeek QA final message was truncated")
                                verdict = parse_codex_qa_verdict(str(dsh_res.get("final_message") or ""), target_sha)
                                passed = verdict["verdict"] == "PASS"
                                engine.receive_client_report(
                                    task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, report_id=report_id,
                                    event_type="QA_PASSED" if passed else "QA_FAILED",
                                    payload={
                                        **verdict,
                                        "verdict": "PASSED" if passed else "FAILED",
                                        **({} if passed else {"failure_kind": "candidate"}),
                                        "external_session_id": dsh_res.get("external_session_id") or "",
                                    },
                                    commit_sha=verdict["checked_sha"],
                                    evidence_ref=str(stop_ev),
                                    source="deepseek_adapter",
                                    worktree_manager=orchestrator.worktree_manager if orchestrator else None,
                                )
                            except (ValueError, RecursionError, EngineError) as exc:
                                reason = f"{exc.code}: {exc.detail}" if isinstance(exc, EngineError) else str(exc)
                                engine.pause_qa_review(
                                    attempt_id=aid_bg, dispatch_id=did_bg,
                                    reason=reason[:500], source="deepseek_adapter",
                                )
                        elif outcome in ("UNCERTAIN", "SUPPRESSED_DUPLICATE"):
                            engine.hold_uncertain_dispatch(
                                attempt_id=aid_bg, dispatch_id=did_bg, source="deepseek_adapter",
                            )
                        else:
                            if wt_bg and orchestrator is not None:
                                await asyncio.to_thread(
                                    orchestrator.cleanup_attempt_worktree,
                                    repo_ref=repo_bg, worktree_path=wt_bg,
                                )
                            fail_detail = str(
                                (dsh_res.get("launch") or {}).get("detail")
                                or (dsh_res.get("gate") or {}).get("reason")
                                or f"deepseek QA outcome={outcome} exit_code={dsh_res.get('exit_code')}"
                            )
                            engine.pause_qa_review(
                                attempt_id=aid_bg, dispatch_id=did_bg,
                                reason=fail_detail, source="deepseek_adapter",
                            )
                    except (Exception, asyncio.CancelledError):
                        try:
                            engine.hold_uncertain_dispatch(
                                attempt_id=aid_bg, dispatch_id=did_bg, source="deepseek_adapter",
                            )
                        except Exception:
                            pass

                bg_tasks = getattr(r.app.state, "codex_bg_tasks", None)
                if bg_tasks is None:
                    bg_tasks = set()
                    r.app.state.codex_bg_tasks = bg_tasks
                launch_started = True
                bg_task = asyncio.create_task(_run_deepseek_qa_background())
                bg_tasks.add(bg_task)
                bg_task.add_done_callback(bg_tasks.discard)

                result["attempt"] = engine.get_attempt(aid_bg)
                result["deepseek_dispatch"] = {
                    "outcome": "ACCEPTED_ASYNC",
                    "dispatched": True,
                    "entrypoint": "deepseek_harness_headless",
                    "dispatch_mode": "qa_readonly",
                    "task_id": tid_bg,
                    "attempt_id": aid_bg,
                    "dispatch_id": did_bg,
                }
                return JSONResponse(result, status_code=201)
            except (Exception, asyncio.CancelledError) as exc:
                if launch_started:
                    engine.hold_uncertain_dispatch(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        source="deepseek_adapter",
                    )
                    raise
                if prepared_wt_path and orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                paused = engine.pause_qa_review(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"DeepSeek QA unavailable: {exc}",
                    source="deepseek_adapter",
                )
                return JSONResponse(
                    {
                        "code": "QA_PAUSED",
                        "detail": str(exc),
                        "qa_status": "PAUSED",
                        "attempt": paused,
                    },
                    status_code=503,
                )

        if is_codex_qa:
            task = engine.get_task(body.task_id)
            attempt = qa_attempt
            target_sha = str(result.get("target_commit_sha") or "")
            prepared_wt_path: str | None = None
            launch_started = False
            try:
                if orchestrator is not None:
                    wt_info = await asyncio.to_thread(
                        orchestrator.prepare_worktree_for_attempt,
                        task=task,
                        attempt=attempt,
                        checkout_sha=target_sha,
                    )
                    if wt_info is not None:
                        attempt = wt_info["attempt"]
                        prepared_wt_path = wt_info["worktree_path"]
                        result["attempt"] = attempt
                        result["worktree"] = {
                            "worktree_path": wt_info["worktree_path"],
                            "base_sha": wt_info["base_sha"],
                            "detached": wt_info["detached"],
                            "clean": wt_info["clean"],
                            "read_only_qa": True,
                        }

                resolved_workspace = str(
                    attempt.get("workspace_path")
                    or body.workspace_path
                    or task.get("workspace_path")
                    or ""
                ).strip()
                if not resolved_workspace and task.get("repo_ref"):
                    repo_ref_str = str(task.get("repo_ref") or "").strip()
                    if orchestrator is not None:
                        mapped_repo = orchestrator.resolve_repo_path(repo_ref_str)
                        if mapped_repo:
                            resolved_workspace = str(mapped_repo)
                    if not resolved_workspace:
                        try:
                            repo_path = Path(repo_ref_str)
                            if repo_path.is_absolute() and repo_path.is_dir():
                                resolved_workspace = str(repo_path)
                        except OSError:
                            pass
                if not resolved_workspace:
                    engine.pause_qa_review(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason="codex QA dispatch requires an explicit authorized workspace_path or isolated worktree",
                        source="codex_cli_adapter",
                    )
                    return JSONResponse(
                        {
                            "code": "WORKSPACE_REQUIRED",
                            "detail": "Codex 独立复核必须提供显式授权工作区或隔离 worktree",
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                        },
                        status_code=422,
                    )

                criteria_lines = "\n".join(f"- {c}" for c in (task.get("acceptance_criteria") or []))
                prompt = (
                    f"[QA_READONLY {task['task_id']}/{attempt['attempt_id']}/{attempt['dispatch_id']}] "
                    f"请对目标提交 {target_sha or '(未指定)'} 执行只读独立复核：{task.get('objective') or ''}\n"
                    f"上下文：{task.get('context') or ''}\n"
                    f"验收标准：\n{criteria_lines}"
                ).strip()
                entrypoint = (body.client_entrypoint or "").strip() or "codex_cli_exec"
                resolved_effort = str(attempt.get("effort") or body.effort or "medium").strip().lower()

                pre_gate = await asyncio.to_thread(
                    active_codex_adapter.check_quota_gate,
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    allow_v1_override_id=body.override_id,
                    require_attempt=True,
                    requested_model=attempt["model_id"],
                    requested_effort=resolved_effort,
                )
                if not pre_gate.get("allowed"):
                    if prepared_wt_path and orchestrator is not None:
                        await asyncio.to_thread(
                            orchestrator.cleanup_attempt_worktree,
                            repo_ref=str(task.get("repo_ref") or ""),
                            worktree_path=prepared_wt_path,
                        )
                    gate_code = str(pre_gate.get("code") or "QUOTA_UNKNOWN")
                    gate_reason = str(pre_gate.get("reason") or "Codex QA gate blocked launch")
                    engine.pause_qa_review(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        reason=f"codex QA gate blocked: {gate_code}: {gate_reason}",
                        source="codex_cli_adapter",
                    )
                    status_code = (
                        403
                        if gate_code in ("TARGET_DISABLED", "APPROVAL_REQUIRED", "CONFIG_INVALID", "AUTH_FAILED", "EXECUTION_ADMISSION_REQUIRED")
                        else 409
                    )
                    return JSONResponse(
                        {
                            "code": gate_code,
                            "detail": gate_reason,
                            "attempt": engine.get_attempt(attempt["attempt_id"]),
                            "codex_dispatch": {"outcome": "GATE_BLOCKED", "gate": pre_gate},
                        },
                        status_code=status_code,
                    )

                tid_bg = task["task_id"]
                aid_bg = attempt["attempt_id"]
                did_bg = attempt["dispatch_id"]
                model_bg = attempt["model_id"]
                override_bg = body.override_id
                wt_bg = prepared_wt_path
                repo_bg = str(task.get("repo_ref") or "")

                async def _run_codex_qa_background() -> None:
                    try:
                        verdict_example = json.dumps({"verdict": "PASS", "checked_sha": target_sha, "findings": []})
                        codex_res = await asyncio.to_thread(
                            active_codex_adapter.trigger_attempt,
                            task_id=tid_bg,
                            attempt_id=aid_bg,
                            dispatch_id=did_bg,
                            prompt=(
                                f"{prompt}\n\nEnd your final message with one fenced JSON verdict. "
                                "Use PASS only if the checkout matches the target SHA and the candidate passes review. "
                                "Use FAIL for defects in that candidate and include at least one concrete finding. "
                                "If the SHA cannot be verified or review is inconclusive, omit the verdict block. "
                                "Set checked_sha to the full SHA you actually reviewed. Use only these fields:\n"
                                f"```json\n{verdict_example}\n```"
                            ),
                            workspace_path=resolved_workspace,
                            entrypoint=entrypoint,
                            model_id=model_bg,
                            effort=resolved_effort,
                            override_id=override_bg,
                            sandbox_mode="read-only",
                            timeout_seconds=600.0,
                        )
                        outcome = str(codex_res.get("outcome") or "")
                        report_id = f"codex-qa-{aid_bg}"
                        if outcome == "COMPLETED":
                            stop_ev = (codex_res.get("stop_confirmation") or {}).get("evidence_ref") or f"codex-exit://{aid_bg}"
                            try:
                                if codex_res.get("final_message_truncated"):
                                    raise ValueError("Codex QA final message was truncated")
                                verdict = parse_codex_qa_verdict(str(codex_res.get("final_message") or ""), target_sha)
                                passed = verdict["verdict"] == "PASS"
                                engine.receive_client_report(
                                    task_id=tid_bg, attempt_id=aid_bg, dispatch_id=did_bg, report_id=report_id,
                                    event_type="QA_PASSED" if passed else "QA_FAILED",
                                    payload={
                                        **verdict,
                                        "verdict": "PASSED" if passed else "FAILED",
                                        **({} if passed else {"failure_kind": "candidate"}),
                                        "thread_id": codex_res.get("thread_id") or "",
                                    },
                                    commit_sha=verdict["checked_sha"],
                                    evidence_ref=str(stop_ev),
                                    source="codex_cli_adapter",
                                    worktree_manager=orchestrator.worktree_manager if orchestrator else None,
                                )
                            except (ValueError, RecursionError, EngineError) as exc:
                                reason = f"{exc.code}: {exc.detail}" if isinstance(exc, EngineError) else str(exc)
                                engine.pause_qa_review(
                                    attempt_id=aid_bg, dispatch_id=did_bg,
                                    reason=reason[:500], source="codex_cli_adapter",
                                )
                        elif outcome in ("UNCERTAIN", "SUPPRESSED_DUPLICATE"):
                            engine.hold_uncertain_dispatch(
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                source="codex_cli_adapter",
                            )
                        else:
                            if wt_bg and orchestrator is not None:
                                await asyncio.to_thread(
                                    orchestrator.cleanup_attempt_worktree,
                                    repo_ref=repo_bg,
                                    worktree_path=wt_bg,
                                )
                            fail_detail = str(
                                (codex_res.get("launch") or {}).get("detail")
                                or f"codex QA outcome={outcome} exit_code={codex_res.get('exit_code')}"
                            )
                            engine.pause_qa_review(
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                reason=fail_detail,
                                source="codex_cli_adapter",
                            )
                    except (Exception, asyncio.CancelledError):
                        try:
                            engine.hold_uncertain_dispatch(
                                attempt_id=aid_bg,
                                dispatch_id=did_bg,
                                source="codex_cli_adapter",
                            )
                        except Exception:
                            pass

                bg_tasks = getattr(r.app.state, "codex_bg_tasks", None)
                if bg_tasks is None:
                    bg_tasks = set()
                    r.app.state.codex_bg_tasks = bg_tasks
                launch_started = True
                bg_task = asyncio.create_task(_run_codex_qa_background())
                bg_tasks.add(bg_task)
                bg_task.add_done_callback(bg_tasks.discard)

                result["attempt"] = engine.get_attempt(aid_bg)
                result["codex_dispatch"] = {
                    "outcome": "ACCEPTED_ASYNC",
                    "dispatched": True,
                    "entrypoint": entrypoint,
                    "dispatch_mode": "qa_readonly",
                    "task_id": tid_bg,
                    "attempt_id": aid_bg,
                    "dispatch_id": did_bg,
                }
                return JSONResponse(result, status_code=201)
            except (Exception, asyncio.CancelledError) as exc:
                if launch_started:
                    engine.hold_uncertain_dispatch(
                        attempt_id=attempt["attempt_id"],
                        dispatch_id=attempt["dispatch_id"],
                        source="codex_cli_adapter",
                    )
                    raise
                if prepared_wt_path and orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                paused = engine.pause_qa_review(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"Codex QA unavailable: {exc}",
                    source="codex_cli_adapter",
                )
                return JSONResponse(
                    {
                        "code": "QA_PAUSED",
                        "detail": str(exc),
                        "qa_status": "PAUSED",
                        "attempt": paused["attempt"],
                        "task": paused["task"],
                    },
                    status_code=503,
                )

        if orchestrator is not None:
            task = engine.get_task(body.task_id)
            attempt = result["attempt"]
            target_sha = str(result.get("target_commit_sha") or "")
            prepared_wt_path: str | None = None
            try:
                wt_info = await asyncio.to_thread(
                    orchestrator.prepare_worktree_for_attempt,
                    task=task,
                    attempt=attempt,
                    checkout_sha=target_sha,
                )
                if wt_info is not None:
                    attempt = wt_info["attempt"]
                    prepared_wt_path = wt_info["worktree_path"]
                    result["attempt"] = attempt
                    result["worktree"] = {
                        "worktree_path": wt_info["worktree_path"],
                        "base_sha": wt_info["base_sha"],
                        "detached": wt_info["detached"],
                        "clean": wt_info["clean"],
                        "read_only_qa": True,
                    }

                bridge_info = await orchestrator.forward_dispatch_to_bridge(
                    task=task,
                    attempt=attempt,
                    conversation_id=body.conversation_id,
                    session_id=body.session_id,
                    dispatch_mode="qa_readonly",
                    target_commit_sha=target_sha,
                )
                if bridge_info is not None:
                    result["attempt"] = engine.get_attempt(attempt["attempt_id"])
                    result["bridge_dispatch"] = bridge_info
            except Exception as exc:
                if isinstance(exc, EngineError) and exc.code in ("DISPATCH_UNCERTAIN", "BRIDGE_UNAVAILABLE"):
                    engine.hold_uncertain_dispatch(attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"],
                                                   source="orchestrator")
                    raise
                if prepared_wt_path:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree,
                        repo_ref=str(task.get("repo_ref") or ""),
                        worktree_path=prepared_wt_path,
                    )
                # When Hydrogen QA is unavailable, PAUSE QA cleanly and NEVER fall back to Neon!
                paused = engine.pause_qa_review(
                    attempt_id=attempt["attempt_id"],
                    dispatch_id=attempt["dispatch_id"],
                    reason=f"Hydrogen QA unavailable: {exc}",
                    source="orchestrator",
                )
                return JSONResponse(
                    {
                        "code": "QA_PAUSED",
                        "detail": f"Hydrogen 独立 QA 不可用，已暂停复核（禁止回退给原执行者 Neon）：{exc}",
                        "fallback_to_neon": False,
                        "attempt": paused,
                    },
                    status_code=503,
                )

        return JSONResponse(result, status_code=201)

    def writer_header(r: Request) -> str:
        token = r.headers.get("x-session-token", "").strip()
        if not token or r.headers.get("authorization") or r.cookies:
            raise EngineError(403, "AUTH_FAILED", "仅接受独占派单会话，不接受控制端或普通 Bearer")
        return token

    async def client_report_endpoint(r: Request):
        token = writer_header(r)
        body = await payload(r, V1ClientReportInput)
        res = await asyncio.to_thread(
            engine.receive_client_report, worktree_manager=getattr(orchestrator, "worktree_manager", None),
            task_id=body.task_id,
            attempt_id=body.attempt_id,
            dispatch_id=body.dispatch_id,
            report_id=body.report_id,
            event_type=body.event_type,
            payload=body.payload,
            commit_sha=body.commit_sha,
            evidence_ref=body.evidence_ref,
            session_id=body.session_id,
            source="bridge_client", writer_token=token,
        )
        if orchestrator is not None and res.get("outcome") == "RECORDED":
            if res.get("returned"):
                res["rework"] = await orchestrator.rework_once(body.task_id, body.attempt_id)
            ver = await asyncio.to_thread(
                orchestrator.auto_verify_on_submitted,
                task_id=body.task_id,
                attempt_id=body.attempt_id,
                report_result={"status": res.get("outcome"), "attempt": res.get("attempt")},
                event_type=body.event_type,
            )
            if ver is not None:
                res["verification"] = ver
        status_code = 202 if res.get("outcome") == "PENDING_VERIFICATION" else 200
        return JSONResponse(res, status_code=status_code)

    _RESERVED_MCP_REPORT_KEYS = frozenset(
        {
            "mcp_binding_id",
            "mcp_client_app",
            "mcp_session_id",
            "model_verification",
            "session_id",
            "event_type",
            "commit_sha",
            "actor",
            "member",
            "client",
            "source",
            "writer",
            "session_token",
            "authorization",
        }
    )

    async def mcp_report_endpoint(r: Request):
        binding = resolve_scoped_mcp_binding(r)
        body = await payload(r, V1ClientReportInput)
        att = engine.get_attempt(body.attempt_id)
        if att["task_id"] != body.task_id or att["dispatch_id"] != body.dispatch_id:
            raise Problem(404, "attempt/task/dispatch 三元组不匹配")
        if str(att.get("model_id") or "").strip().lower() != str(binding.get("model_id") or "").strip().lower():
            raise Problem(403, "当前 MCP 绑定模型与被派发尝试的模型不一致，拒绝回报")
        bound_session_id = str(att.get("session_id") or "").strip()
        if not bound_session_id:
            raise Problem(403, "该尝试未绑定独占派发会话，拒绝经 MCP 通道回报")
        if body.session_id is not None and body.session_id != bound_session_id:
            raise Problem(403, "回报声明的会话与实际派发会话不一致")
        sess_rec = engine.get_session(bound_session_id)
        ext_ref = str(sess_rec.get("external_session_ref") or "").strip()
        if not ext_ref or ext_ref != str(binding.get("session_id") or "").strip():
            raise Problem(403, "当前 MCP 绑定会话与被派发尝试的独占会话不一致，拒绝回报")
        if sess_rec.get("mcp_member_id"):
            mcp_readonly.enrolled(r.app, engine, sess_rec["mcp_member_id"], binding["binding_id"])
        raw_payload = dict(body.payload or {})
        forbidden_keys = sorted(k for k in raw_payload if k in _RESERVED_MCP_REPORT_KEYS)
        if forbidden_keys:
            raise Problem(422, f"回报载荷禁止传入服务端保留审计字段: {', '.join(forbidden_keys)}")
        clean_payload = dict(raw_payload)
        clean_payload["mcp_binding_id"] = binding["binding_id"]
        clean_payload["mcp_client_app"] = binding["client_app"]
        clean_payload["mcp_session_id"] = binding["session_id"]
        res = await asyncio.to_thread(
            engine.receive_client_report,
            worktree_manager=getattr(orchestrator, "worktree_manager", None),
            task_id=body.task_id,
            attempt_id=body.attempt_id,
            dispatch_id=body.dispatch_id,
            report_id=body.report_id,
            event_type=body.event_type,
            payload=clean_payload,
            commit_sha=body.commit_sha,
            evidence_ref=body.evidence_ref,
            session_id=bound_session_id,
            mcp_binding_id=binding["binding_id"],
            source=f"mcp:{binding['client_app']}:{binding['session_id']}",
        )
        if orchestrator is not None and res.get("outcome") == "RECORDED":
            if res.get("returned"):
                res["rework"] = await orchestrator.rework_once(body.task_id, body.attempt_id)
            ver = await asyncio.to_thread(
                orchestrator.auto_verify_on_submitted,
                task_id=body.task_id,
                attempt_id=body.attempt_id,
                report_result={"status": res.get("outcome"), "attempt": res.get("attempt")},
                event_type=body.event_type,
            )
            if ver is not None:
                res["verification"] = ver
        status_code = 202 if res.get("outcome") == "PENDING_VERIFICATION" else 200
        return JSONResponse(res, status_code=status_code)

    async def pool_state_endpoint(r: Request):
        require_verified_read_auth(r)
        return JSONResponse(engine.get_pool_state(r.path_params["pool_id"]))

    async def pool_sync_endpoint(r: Request):
        require_control_auth(r)
        pool_id = r.path_params["pool_id"]
        res = engine.sync_pool_from_observations(pool_id)
        status_code = 200 if res.get("synced") else 409
        return JSONResponse(res, status_code=status_code)

    async def overrides_endpoint(r: Request):
        if r.method == "GET":
            require_verified_read_auth(r)
            task_id = r.query_params.get("task_id") or None
            limit = integer(r, "limit", 50, 1, 200)
            return JSONResponse({"overrides": engine.list_overrides(task_id=task_id, limit=limit)})
        require_owner(r)
        body = await payload(r, V1OverrideInput)
        rec = engine.grant_audit_override(
            actor="owner",
            reason=body.reason,
            account_ref=body.account_ref,
            pool_id=body.pool_id,
            task_id=body.task_id,
            ttl_seconds=body.ttl_seconds,
        )
        return JSONResponse(rec, status_code=201)

    async def events_endpoint(r: Request):
        require_verified_read_auth(r)
        task_id = r.query_params.get("task_id") or None
        after_seq = integer(r, "after_seq", 0, 0, 2**63 - 1)
        limit = integer(r, "limit", 100, 1, 500)
        return JSONResponse({"events": engine.list_events(task_id=task_id, after_seq=after_seq, limit=limit)})

    def fast_forward_and_approve(task_id: str, body: V1ApproveMergeInput) -> dict[str, Any]:
        # Serialize the preflight, checkout and approval against task/QA state changes.
        with engine._lock:
            task = engine.get_task(task_id)
            if task["status"] != "VERIFIED":
                raise EngineError(409, "TASK_NOT_VERIFIED", "任务尚未通过自动验证")
            if (task["verified_attempt_id"], task["verified_commit_sha"], task["verified_evidence_ref"]) != (
                body.attempt_id, body.commit_sha, body.evidence_ref
            ):
                raise EngineError(409, "STALE_APPROVAL", "候选提交或验证证据已改变")
            if task["active_attempt_id"]:
                raise EngineError(409, "ATTEMPT_IN_FLIGHT", "独立复核尚未完成")
            review = engine.review_constraints(task)
            if review["rejected"]:
                raise EngineError(409, "QA_REJECTED", "独立复核未通过")
            if not review["passed"]:
                raise EngineError(409, "QA_REQUIRED", "当前候选提交尚未通过独立复核")
            clean_reason = body.reason.strip()
            if not clean_reason or len(clean_reason) > 500:
                raise EngineError(422, "INVALID_REQUEST", "请填写 1-500 字的审批说明")
            repo = orchestrator.resolve_repo_path(task["repo_ref"]) if orchestrator else None
            if repo is None:
                raise EngineError(409, "REPO_NOT_MAPPED", "任务没有可用的本地映射仓库")
            manager = orchestrator.worktree_manager
            git = manager._run_git
            try:
                top = git(repo, "rev-parse", "--show-toplevel").stdout.strip()
                if Path(top).resolve() != repo.resolve():
                    raise EngineError(409, "REPO_NOT_MAPPED", "映射路径不是仓库根目录")
                previous_branch = git(repo, "symbolic-ref", "--quiet", "HEAD", check=False).stdout.strip()
                previous_head = git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
                sha = manager.resolve_commit(repo, body.commit_sha)
                if git(repo, "--no-optional-locks", "-c", "core.fsmonitor=false", "status",
                       "--porcelain", "--untracked-files=all", "--ignore-submodules=none").stdout:
                    raise EngineError(409, "DIRTY_WORKTREE", "本地工作区有未提交的改动")
                if git(repo, "merge-base", "--is-ancestor", "HEAD", sha, check=False).returncode:
                    raise EngineError(409, "NOT_FAST_FORWARD", "当前 HEAD 无法快进到候选提交")
                git(repo, "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false",
                    "-c", "submodule.recurse=false", "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", sha)
                merged_sha = git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
            except (WorktreeError, OSError, subprocess.SubprocessError):
                raise EngineError(409, "GIT_MERGE_FAILED", "Git 快进操作失败，请核对本地仓库") from None
            if merged_sha != sha:
                raise EngineError(409, "HEAD_CHANGED", "本地 HEAD 已改变，请核对仓库")
            try:
                return engine.approve_merge(
                    actor="owner", task_id=task_id, attempt_id=body.attempt_id,
                    commit_sha=body.commit_sha, evidence_ref=body.evidence_ref,
                    merged_sha=merged_sha, reason=clean_reason,
                )
            except Exception:
                rolled_back = False
                try:
                    cur_branch = git(repo, "symbolic-ref", "--quiet", "HEAD", check=False).stdout.strip()
                    cur_head = git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
                    cur_dirty = git(repo, "--no-optional-locks", "-c", "core.fsmonitor=false", "status",
                                    "--porcelain", "--untracked-files=all", "--ignore-submodules=none").stdout
                    if cur_branch == previous_branch and cur_head == merged_sha and not cur_dirty:
                        git(repo, "-c", "core.fsmonitor=false", "reset", "--hard", "--quiet", previous_head)
                        restored = git(repo, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
                        rolled_back = restored == previous_head
                except (WorktreeError, OSError, subprocess.SubprocessError):
                    rolled_back = False
                if not rolled_back:
                    raise EngineError(
                        409,
                        "MERGE_ROLLBACK_REQUIRED",
                        f"本地仓库已快进至 {merged_sha}，但审批落库失败且无法安全自动回滚，请人工核对仓库与任务状态",
                    ) from None
                raise

    async def approve_merge_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1ApproveMergeInput)
        task_id = r.path_params["task_id"]
        if body.execute_git_merge:
            task = await asyncio.to_thread(fast_forward_and_approve, task_id, body)
        else:
            task = engine.approve_merge(
                actor="owner", task_id=task_id, attempt_id=body.attempt_id,
                commit_sha=body.commit_sha, evidence_ref=body.evidence_ref,
                merged_sha=body.merged_sha, reason=body.reason,
            )
        return JSONResponse(task, status_code=200)

    def cancel_attempt(attempt_id: str, body: V1AttemptCancelInput) -> dict[str, Any]:
        ids = {"attempt_id": attempt_id, "dispatch_id": body.dispatch_id}
        reason = body.reason.strip()
        if not reason:
            raise EngineError(422, "INVALID_REQUEST", "请填写取消原因")

        result = engine.request_cancel(actor="owner", task_id=body.task_id, reason=reason,
                                       release_after_stop=body.force_release, **ids)
        if desktop_fusion is not None:
            desktop_fusion.request_cancel(body.dispatch_id)
        return result

    async def cancel_attempt_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1AttemptCancelInput)
        return JSONResponse(await asyncio.to_thread(cancel_attempt, r.path_params["attempt_id"], body))

    async def close_task_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1CloseTaskInput)
        task = engine.close_task(
            actor="owner",
            task_id=r.path_params["task_id"],
            close_reason=body.close_reason,
        )
        return JSONResponse(task, status_code=200)

    async def unfreeze_task_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1ReasonInput)
        task = engine.unfreeze_task(
            actor="owner",
            task_id=r.path_params["task_id"],
            reason=body.reason,
        )
        return JSONResponse(task, status_code=200)

    async def reopen_task_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1ReopenInput)
        task = engine.reopen_verified_task(
            actor="owner",
            attempt_id=body.attempt_id,
            commit_sha=body.commit_sha,
            task_id=r.path_params["task_id"],
            reason=body.reason,
        )
        return JSONResponse(task, status_code=200)

    async def reconcile_endpoint(r: Request):
        require_control_auth(r)
        moved = engine.reconcile_timeouts()
        return JSONResponse({"reconciling": moved})

    async def resolve_reconciliation_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1ResolveReconcileInput)
        att = engine.resolve_reconciliation(
            attempt_id=r.path_params["attempt_id"],
            dispatch_id=body.dispatch_id,
            observed_status=body.observed_status,
            commit_sha=body.commit_sha,
            evidence_ref=body.evidence_ref,
            reason=body.reason,
            extend_lease_seconds=body.extend_lease_seconds,
            source="owner",
        )
        return JSONResponse({"attempt": att}, status_code=200)

    async def profiles_endpoint(r: Request):
        require_verified_read_auth(r)
        return JSONResponse(
            {
                "schema_version": engine.profiles.schema_version,
                "phase": engine.profiles.phase,
                "active_route_models": list(engine.profiles.active_route_models),
                "models": engine.profiles.list_profiles(),
            }
        )

    async def toggle_model_endpoint(r: Request):
        _, session = require_control_auth(r)
        actor = session.role if session else "owner"
        model_id = str(r.path_params.get("model_id") or "").strip()
        body = await payload(r, V1ModelToggleInput)
        result = engine.toggle_model_enabled(
            actor=actor,
            model_id=model_id,
            enabled=body.enabled,
            effort=body.effort,
            tier=body.tier,
            max_effort_ceiling=body.max_effort_ceiling,
        )
        return JSONResponse(result, status_code=200)

    async def client_capabilities_endpoint(r: Request):
        require_verified_read_auth(r)
        caps = engine.get_client_capabilities()
        broker = getattr(r.app.state, "desktop_fusion", None) or desktop_fusion
        caps["desktop_fusion"] = (
            broker.status_snapshot() if broker is not None else {"heartbeat_ttl_seconds": 45.0, "clients": {}}
        )
        return JSONResponse(caps)

    async def param_evidence_endpoint(r: Request):
        token = writer_header(r)
        body = await payload(r, V1ParamEvidenceInput)
        res = engine.record_attempt_param_evidence(
            task_id=body.task_id, session_id=body.session_id, writer_token=token,
            attempt_id=r.path_params["attempt_id"],
            dispatch_id=body.dispatch_id,
            observed_model=body.observed_model,
            observed_effort=body.observed_effort,
            observed_provider=body.observed_provider,
            evidence_ref=body.evidence_ref,
            source="bridge_client",
        )
        return JSONResponse(res, status_code=200)

    async def task_handoffs_endpoint(r: Request):
        tid = r.path_params["task_id"]
        if r.method == "GET":
            require_verified_read_auth(r)
            return JSONResponse({"handoffs": engine.list_handoffs(task_id=tid)})
        _, sess = require_control_auth(r)
        body = await payload(r, V1HandoffRequestInput)
        actor = sess.role if sess is not None else "owner"
        res = engine.request_handoff(
            actor=actor,
            task_id=tid,
            from_attempt_id=body.from_attempt_id,
            trigger_reason=body.trigger_reason,
            next_step=body.next_step,
            trigger_detail=body.trigger_detail,
            verified_progress=body.verified_progress,
            evidence_refs=body.evidence_refs,
            todos=body.todos,
            constraints=body.constraints,
            workspace_path=body.workspace_path,
            candidate_commit_sha=body.candidate_commit_sha,
            requested_model=body.requested_model,
            requested_effort=body.requested_effort,
            requested_client_entrypoint=body.requested_client_entrypoint,
        )
        status_code = 202 if res["handoff"]["status"] == "PENDING_RECONCILE" else 201
        return JSONResponse(res, status_code=status_code)

    async def attempt_stop_confirmation_endpoint(r: Request):
        # Strictly require a dedicated platform-issued runner adapter credential.
        # Normal Owner/Leader Bearer tokens, browser cookies, and worker session tokens are NEVER accepted.
        adapter_token = r.headers.get("x-meow-adapter-token", "").strip()
        if not adapter_token:
            auth_hdr = r.headers.get("authorization", "").strip()
            scheme, _, tok = auth_hdr.partition(" ")
            if scheme.lower() == "adapter" and tok.strip():
                adapter_token = tok.strip()
        if not adapter_token:
            raise Problem(
                403,
                "停写确认入口仅接受独立平台适配器凭据（X-Meow-Adapter-Token / Authorization: Adapter）；禁止普通 Bearer、浏览器会话或原会话令牌签发",
            )
        body = await payload(r, V1AttemptStopConfirmInput)
        res = engine.record_attempt_stop_confirmation(
            attempt_id=r.path_params["attempt_id"],
            dispatch_id=body.dispatch_id,
            client_state=body.client_state,
            evidence_ref=body.evidence_ref,
            adapter_token=adapter_token,
        )
        return JSONResponse(res, status_code=200)

    async def handoff_reconcile_endpoint(r: Request):
        _, sess = require_control_auth(r)
        body = await payload(r, V1HandoffReconcileInput)
        actor = sess.role if sess is not None else "owner"
        res = engine.reconcile_handoff_source(
            actor=actor,
            handoff_id=r.path_params["handoff_id"],
            resolution=body.resolution,
            reason=body.reason,
            candidate_commit_sha=body.candidate_commit_sha,
            evidence_ref=body.evidence_ref,
            stop_evidence_event_id=body.stop_evidence_event_id,
        )
        return JSONResponse(res, status_code=200)

    async def handoff_resume_endpoint(r: Request):
        _, sess, actor, binding, claimed_epoch = require_leader_or_control_with_binding(r)
        idem_key = r.headers.get("idempotency-key", "")
        if not idem_key or not idem_regex.fullmatch(idem_key):
            raise Problem(422, "handoff resume 必须提供有效的 Idempotency-Key")
        body = await payload(r, V1HandoffResumeInput)
        if engine.direct_reader is not None:
            model = body.model or engine.get_handoff(r.path_params["handoff_id"])["requested_model"]
            await engine.refresh_for_dispatch(model or "")
        res = engine.resume_handoff(
            actor=actor,
            handoff_id=r.path_params["handoff_id"],
            dispatch_id=idem_key,
            confirmed_repo_sha=body.confirmed_repo_sha,
            model=body.model,
            effort=body.effort,
            client_entrypoint=body.client_entrypoint,
            workspace_path=body.workspace_path,
            lease_seconds=body.lease_seconds,
            override_id=body.override_id,
            to_session_id=body.to_session_id,
            to_external_session_ref=body.to_external_session_ref,
            require_new_session=body.require_new_session,
            leader_binding_id=_effective_leader_binding_id(sess, actor, binding),
            leader_epoch=claimed_epoch,
        )
        status_code = 200 if res.get("outcome") == "ALREADY_ACCEPTED" else 201
        return JSONResponse(res, status_code=status_code)

    async def handoff_cancel_endpoint(r: Request):
        _, sess = require_control_auth(r)
        body = await payload(r, V1ReasonInput)
        actor = sess.role if sess is not None else "owner"
        res = engine.cancel_handoff(
            actor=actor,
            handoff_id=r.path_params["handoff_id"],
            reason=body.reason,
        )
        return JSONResponse(res, status_code=200)

    def _get_deepseek_key_file(r: Request) -> Path | None:
        state_path = getattr(r.app.state, "deepseek_key_file", None)
        if state_path is not None:
            return Path(state_path)
        return Path(deepseek_key_file) if deepseek_key_file is not None else None

    def _resolve_deepseek_key(r: Request) -> tuple[str | None, str | None]:
        key_file = _get_deepseek_key_file(r)
        if key_file is not None and key_file.is_file():
            try:
                saved = _read_usable_key_str(key_file.read_text(encoding="utf-8"))
            except OSError:
                saved = None
            if saved is not None:
                return saved, "settings_file"
        env_key = _read_usable_key_str(os.environ.get(DEEPSEEK_API_KEY_ENV))
        if env_key is not None:
            return env_key, "env"
        return None, None

    def _get_ds_cred_state(r: Request) -> dict[str, Any]:
        state = getattr(r.app.state, "deepseek_cred_state", None)
        if isinstance(state, dict) and "lock" in state and "generation" in state:
            return state
        return default_ds_cred_state

    def _revoke_deepseek_observation(engine_obj: V1ControlEngine) -> dict[str, Any]:
        if engine_obj.quota_observations_path is None or engine_obj.collector_secret is None:
            raise Problem(503, "额度观测路径或签名密钥未初始化")
        now_dt = datetime.now(timezone.utc)
        exp_dt = now_dt + timedelta(seconds=60.0)
        revocation_row = {
            "pool_id": DEEPSEEK_POOL_ID,
            "provider": DEEPSEEK_EXPECTED_PROVIDER,
            "client_app": DEEPSEEK_EXPECTED_CLIENT_APP,
            "account_ref": "deepseek:wallet",
            "source": DEEPSEEK_COLLECTOR_SOURCE,
            "observation_basis": "deepseek_credentials_cleared",
            "is_available": False,
            "error": "deepseek_credentials_cleared",
            "checked_at": now_dt.isoformat(timespec="seconds"),
            "expires_at": exp_dt.isoformat(timespec="seconds"),
            "ttl_seconds": 60.0,
        }
        update_signed_pool_observation(
            engine_obj.quota_observations_path,
            DEEPSEEK_POOL_ID,
            revocation_row,
            engine_obj.collector_secret,
        )
        return engine_obj.sync_pool_from_observations(DEEPSEEK_POOL_ID)

    def _try_revoke_deepseek_observation(
        engine_obj: V1ControlEngine,
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        try:
            return _revoke_deepseek_observation(engine_obj), None
        except (OSError, TimeoutError, ValueError):
            return None, JSONResponse(
                {
                    "code": "QUOTA_REVOKE_FAILED",
                    "detail": "撤销旧 DeepSeek 额度观测失败，原凭据已保留，请重试",
                },
                status_code=503,
            )

    def _fetch_deepseek_payload_sync(api_key: str, balance_url: str) -> tuple[dict[str, Any] | None, Exception | None]:
        try:
            return fetch_deepseek_balance_http(api_key, api_url=balance_url), None
        except Exception as exc:
            return None, exc

    def _persist_fetched_deepseek(
        *,
        api_key: str,
        balance_url: str,
        fetched_payload: dict[str, Any] | None,
        fetch_exc: Exception | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if engine.quota_observations_path is None or engine.collector_secret is None:
            raise Problem(503, "额度观测路径或签名密钥未初始化")

        def _pre_fetched_fetcher(*_args, **_kwargs) -> dict[str, Any]:
            if fetch_exc is not None:
                raise fetch_exc
            return fetched_payload  # type: ignore[return-value]

        collect_raw = collect_and_write_deepseek_observation(
            engine.quota_observations_path,
            api_key=api_key,
            secret=engine.collector_secret,
            api_url=balance_url,
            fetcher=_pre_fetched_fetcher,
        )
        sync_res = engine.sync_pool_from_observations(DEEPSEEK_POOL_ID)
        return _summarize_deepseek_collect(collect_raw, api_key), sync_res

    # Process-local Owner statement only. Never an identity or admission input.
    def wallet_statement(state, key, wallet):
        if wallet["code"] != "CURRENT":
            state.pop("statement", None)
            return False
        evidence = (_wallet_tag(engine.collector_secret, key), wallet["expires_at"],
                    wallet["balance_cny"], wallet["availability"])
        if state.get("statement") != evidence:
            state.pop("statement", None)
        return evidence

    async def wallet_confirmation(r: Request):
        require_owner(r)
        body = await payload(r, WalletConfirmation) if r.method == "POST" else None
        state = _get_ds_cred_state(r)
        headers = {"Cache-Control": "no-store"}
        with state["lock"]:
            if r.method == "DELETE":
                state.pop("statement", None)
                state.pop("challenge", None)
                return JSONResponse({"owner_confirmed": False}, headers=headers)
            key, _ = _resolve_deepseek_key(r)
            now = engine._now()
            wallet = wallet_query_status(engine.quota_observations_path, key=key,
                                         secret=engine.collector_secret, now=now)
            evidence = wallet_statement(state, key, wallet)
            if not evidence:
                state.pop("challenge", None)
                raise Problem(409, "请先刷新当前钱包余额")
            if r.method in ("GET", "HEAD"):
                challenge = secrets.token_hex(16)
                state["challenge"] = (challenge, evidence, now + 60)
                return JSONResponse({"challenge": challenge, "masked_key": _mask_api_key(key),
                                     "wallet": wallet}, headers=headers)
            pending = state.pop("challenge", None)
            if not pending or pending[:2] != (body.challenge, evidence) or now >= pending[2]:
                raise Problem(409, "确认已失效，请重新核对钱包")
            state["statement"] = evidence
            return JSONResponse({"owner_confirmed": True, "execution_verified": False,
                                 "expires_at": evidence[1]}, headers=headers)

    async def deepseek_quota_settings_get(r: Request):
        require_control_auth(r)
        cred_state = _get_ds_cred_state(r)
        with cred_state["lock"]:
            key, source = _resolve_deepseek_key(r)
            pool = engine.get_pool_state(DEEPSEEK_POOL_ID)
            wallet = wallet_query_status(engine.quota_observations_path, key=key,
                                         secret=engine.collector_secret, now=engine._now())
            wallet_statement(cred_state, key, wallet)
            confirmed = "statement" in cred_state
        adapter = getattr(r.app.state, "deepseek_adapter", None) or deepseek_adapter
        gate = getattr(adapter, "budget_gate", None) or getattr(r.app.state, "gate", None)
        return JSONResponse(
            {
                "owner_confirmed": confirmed,
                "wallet_query": wallet,
                "wake_blockers": list(adapter.wake_blockers()) if adapter else ["ADAPTER_MISSING"],
                "wallet_budget": gate.budget_view()["pools"][DEEPSEEK_POOL_ID] if gate else None,
                "configured": key is not None,
                "masked_key": _mask_api_key(key) if key is not None else None,
                "source": source,
                "pool": pool,
            }
        )

    async def deepseek_quota_settings_post(r: Request):
        require_control_auth(r)
        body = await payload(r, V1DeepSeekKeyInput)
        cleaned_key = _validate_deepseek_api_key(body.api_key)
        key_file = _get_deepseek_key_file(r)
        if key_file is None:
            raise Problem(503, "DeepSeek Key 存储路径未配置")
        if engine.quota_observations_path is None or engine.collector_secret is None:
            raise Problem(503, "额度观测路径或签名密钥未初始化")
        balance_url = getattr(r.app.state, "deepseek_balance_url", None) or DEEPSEEK_BALANCE_URL
        cred_state = _get_ds_cred_state(r)

        with cred_state["lock"]:
            cred_state.pop("statement", None)
            cred_state.pop("challenge", None)
            cred_state["generation"] += 1
            my_gen = cred_state["generation"]
            _, err_resp = _try_revoke_deepseek_observation(engine)
            if err_resp is not None:
                return err_resp
            _write_secret_file_atomic(key_file, cleaned_key)

        fetched_payload, fetch_exc = await asyncio.to_thread(_fetch_deepseek_payload_sync, cleaned_key, balance_url)

        with cred_state["lock"]:
            if cred_state["generation"] != my_gen:
                return JSONResponse(
                    {
                        "code": "CREDENTIAL_CHANGED_IN_FLIGHT",
                        "detail": "凭据在采集过程中已变更，已放弃写入过期余额",
                    },
                    status_code=409,
                )
            collect_summary, sync_res = _persist_fetched_deepseek(
                api_key=cleaned_key,
                balance_url=balance_url,
                fetched_payload=fetched_payload,
                fetch_exc=fetch_exc,
            )

        return JSONResponse(
            {
                "saved": True,
                "configured": True,
                "masked_key": _mask_api_key(cleaned_key),
                "source": "settings_file",
                "collect": collect_summary,
                "sync": sync_res,
            },
            status_code=200,
        )

    async def deepseek_quota_settings_refresh(r: Request):
        require_control_auth(r)
        if engine.quota_observations_path is None or engine.collector_secret is None:
            raise Problem(503, "额度观测路径或签名密钥未初始化")
        balance_url = getattr(r.app.state, "deepseek_balance_url", None) or DEEPSEEK_BALANCE_URL
        cred_state = _get_ds_cred_state(r)

        with cred_state["lock"]:
            key, source = _resolve_deepseek_key(r)
            my_gen = cred_state["generation"]
        if key is None:
            return JSONResponse(
                {
                    "code": "DEEPSEEK_KEY_MISSING",
                    "detail": "请先在设置页填写 DEEPSEEK_API_KEY",
                },
                status_code=409,
            )

        fetched_payload, fetch_exc = await asyncio.to_thread(_fetch_deepseek_payload_sync, key, balance_url)

        with cred_state["lock"]:
            if cred_state["generation"] != my_gen:
                return JSONResponse(
                    {
                        "code": "CREDENTIAL_CHANGED_IN_FLIGHT",
                        "detail": "凭据在刷新过程中已变更，已放弃写入过期余额",
                    },
                    status_code=409,
                )
            cred_state.pop("statement", None)
            cred_state.pop("challenge", None)
            collect_summary, sync_res = _persist_fetched_deepseek(
                api_key=key,
                balance_url=balance_url,
                fetched_payload=fetched_payload,
                fetch_exc=fetch_exc,
            )

        return JSONResponse(
            {
                "configured": True,
                "masked_key": _mask_api_key(key),
                "source": source,
                "collect": collect_summary,
                "sync": sync_res,
            },
            status_code=200,
        )

    async def deepseek_quota_settings_delete(r: Request):
        require_control_auth(r)
        key_file = _get_deepseek_key_file(r)
        balance_url = getattr(r.app.state, "deepseek_balance_url", None) or DEEPSEEK_BALANCE_URL
        cred_state = _get_ds_cred_state(r)

        with cred_state["lock"]:
            cred_state.pop("statement", None)
            cred_state.pop("challenge", None)
            cred_state["generation"] += 1
            my_gen = cred_state["generation"]
            sync_res, err_resp = _try_revoke_deepseek_observation(engine)
            if err_resp is not None:
                return err_resp
            if key_file is not None:
                key_file.unlink(missing_ok=True)
            env_key = _read_usable_key_str(os.environ.get(DEEPSEEK_API_KEY_ENV))

        collect_summary: dict[str, Any] | None = None
        if env_key is not None:
            fetched_payload, fetch_exc = await asyncio.to_thread(_fetch_deepseek_payload_sync, env_key, balance_url)
            with cred_state["lock"]:
                if cred_state["generation"] == my_gen:
                    collect_summary, sync_res = _persist_fetched_deepseek(
                        api_key=env_key,
                        balance_url=balance_url,
                        fetched_payload=fetched_payload,
                        fetch_exc=fetch_exc,
                    )

        out: dict[str, Any] = {
            "cleared": True,
            "configured": env_key is not None,
            "masked_key": _mask_api_key(env_key) if env_key is not None else None,
            "source": "env" if env_key is not None else None,
            "sync": sync_res,
        }
        if collect_summary is not None:
            out["collect"] = collect_summary
        return JSONResponse(out, status_code=200)

    async def pipeline_outbox_endpoint(r: Request):
        require_verified_read_auth(r)
        task_id = (r.query_params.get("task_id") or "").strip() or None
        status = (r.query_params.get("status") or "").strip().upper() or None
        limit = integer(r, "limit", 50, 1, 200)
        return JSONResponse({"items": engine.list_pipeline_outbox(task_id=task_id, status=status, limit=limit)})

    async def pipeline_await_endpoint(r: Request):
        require_verified_read_auth(r)
        raw_ids = (r.query_params.get("task_ids") or "").strip()
        task_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]
        if not task_ids:
            raise Problem(422, "必须提供 task_ids 查询参数（逗号分隔）")
        if len(task_ids) > 20:
            raise Problem(422, "单次最多等待 20 个任务")
        raw_timeout = (r.query_params.get("timeout_s") or "300").strip()
        try:
            timeout_s = float(raw_timeout)
        except ValueError:
            raise Problem(422, "timeout_s 必须为数字")
        if not (0.05 <= timeout_s <= 600.0):
            raise Problem(422, "timeout_s 必须在 0.05 到 600 之间")
        wait_all = (r.query_params.get("wait_all") or "").strip().lower() in ("1", "true", "yes")
        active_sched = getattr(r.app.state, "v1_scheduler", None) or scheduler or PipelineScheduler(engine)
        res = await active_sched.await_tasks(
            task_ids, timeout_s=timeout_s, wait_all=wait_all, is_disconnected=r.is_disconnected,
        )
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    async def pipeline_events_stream_endpoint(r: Request):
        require_verified_read_auth(r)
        task_filter = (r.query_params.get("task_id") or "").strip() or None
        once = (r.query_params.get("once") or "").strip().lower() in ("1", "true", "yes")
        configured_sched = getattr(r.app.state, "v1_scheduler", None) or scheduler

        async def _event_gen():
            active_sched = configured_sched
            ephemeral = active_sched is None
            queue = None
            try:
                if active_sched is None:
                    active_sched = PipelineScheduler(engine)
                    active_sched._loop = asyncio.get_running_loop()
                    engine.add_state_listener(active_sched._on_engine_notification)
                    active_sched._listener_registered = True
                queue = active_sched.subscribe_sse()
                yield f"event: connected\ndata: {json.dumps({'ok': True, 'task_id': task_filter}, ensure_ascii=False)}\n\n"
                if once:
                    return
                while True:
                    if await r.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if ev.get("kind") == "shutdown":
                        break
                    if task_filter and ev.get("task_id") != task_filter:
                        continue
                    yield f"event: pipeline\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                return
            finally:
                if active_sched is not None and queue is not None:
                    active_sched.unsubscribe_sse(queue)
                if ephemeral and active_sched is not None:
                    engine.remove_state_listener(active_sched._on_engine_notification)
                    active_sched._listener_registered = False

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def leader_lease_get_endpoint(r: Request):
        require_verified_read_auth(r)
        return JSONResponse(engine.get_leader_lease(), headers={"Cache-Control": "no-store"})

    async def leader_lease_acquire_endpoint(r: Request):
        body = await payload(r, V1LeaderLeaseAcquireInput)
        if body.force:
            # Force takeover / manual leader switch strictly requires verified Owner auth (never plain browser leader cookie!)
            require_owner(r)
            res = engine.acquire_leader_lease(
                actor="owner",
                holder_binding_id=body.holder_binding_id,
                holder_model_id=body.holder_model_id,
                holder_client_app=body.holder_client_app,
                holder_session_id=body.holder_session_id,
                ttl_seconds=body.ttl_seconds,
                force=True,
                expected_epoch=body.expected_epoch,
                handoff_note=body.handoff_note,
            )
            return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})

        _, sess, actor, binding, _ = require_leader_or_control_with_binding(r)
        if binding is not None:
            res = engine.acquire_leader_lease(
                actor="leader",
                holder_binding_id=binding["binding_id"],
                holder_model_id=str(binding.get("model_id") or body.holder_model_id),
                holder_client_app=str(binding.get("client_app") or body.holder_client_app),
                holder_session_id=str(binding.get("session_id") or body.holder_session_id),
                ttl_seconds=body.ttl_seconds,
                force=False,
                expected_epoch=body.expected_epoch,
                handoff_note=body.handoff_note,
            )
            return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})
        if actor == "owner" and sess is None:
            res = engine.acquire_leader_lease(
                actor="owner",
                holder_binding_id=body.holder_binding_id,
                holder_model_id=body.holder_model_id,
                holder_client_app=body.holder_client_app,
                holder_session_id=body.holder_session_id,
                ttl_seconds=body.ttl_seconds,
                force=False,
                expected_epoch=body.expected_epoch,
                handoff_note=body.handoff_note,
            )
            return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})
        # Local browser session without Owner confirmation must bind its own verifiable session holder ID
        sess_holder = f"web:{sess.session_id[:16]}"
        res = engine.acquire_leader_lease(
            actor="leader",
            holder_binding_id=sess_holder,
            holder_model_id=body.holder_model_id or "web_workbench",
            holder_client_app="workbench",
            holder_session_id=sess.session_id[:16],
            ttl_seconds=body.ttl_seconds,
            force=False,
            expected_epoch=body.expected_epoch,
            handoff_note=body.handoff_note,
        )
        return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})

    async def leader_lease_heartbeat_endpoint(r: Request):
        _, sess, actor, binding, _ = require_leader_or_control_with_binding(r)
        body = await payload(r, V1LeaderLeaseHeartbeatInput)
        if binding is not None:
            holder_bid = binding["binding_id"]
        elif actor == "owner" and sess is None:
            holder_bid = body.holder_binding_id
        else:
            holder_bid = f"web:{sess.session_id[:16]}"
        res = engine.heartbeat_leader_lease(
            holder_binding_id=holder_bid,
            epoch=body.epoch,
            ttl_seconds=body.ttl_seconds,
        )
        return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})

    async def leader_lease_release_endpoint(r: Request):
        _, sess, actor, binding, _ = require_leader_or_control_with_binding(r)
        body = await payload(r, V1LeaderLeaseReleaseInput)
        if binding is not None:
            res = engine.release_leader_lease(
                actor="leader",
                holder_binding_id=binding["binding_id"],
                epoch=body.epoch,
                handoff_note=body.handoff_note,
            )
            return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})
        if sess is not None and body.holder_binding_id and body.holder_binding_id != f"web:{sess.session_id[:16]}":
            # Releasing another holder's lease strictly requires Owner confirmation!
            require_owner(r)
            res = engine.release_leader_lease(
                actor="owner",
                holder_binding_id=body.holder_binding_id,
                epoch=body.epoch,
                handoff_note=body.handoff_note,
            )
            return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})
        if actor == "owner" and sess is None:
            res = engine.release_leader_lease(
                actor="owner",
                holder_binding_id=body.holder_binding_id,
                epoch=body.epoch,
                handoff_note=body.handoff_note,
            )
            return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})
        res = engine.release_leader_lease(
            actor="leader",
            holder_binding_id=f"web:{sess.session_id[:16]}",
            epoch=body.epoch,
            handoff_note=body.handoff_note,
        )
        return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})

    async def leader_standby_order_endpoint(r: Request):
        require_owner(r)
        body = await payload(r, V1LeaderStandbyOrderInput)
        res = engine.set_leader_standby_order(actor="owner", standby_order=body.standby_order)
        return JSONResponse(res, status_code=200, headers={"Cache-Control": "no-store"})

    async def leader_brief_endpoint(r: Request):
        # Strictly restrict battle brief to Owner, local workbench, or Owner-bound Leader MCP (never arbitrary workers)
        require_leader_or_control_auth(r)
        readings = None
        if subscription_view is not None:
            try:
                sub = await subscription_view()
                if isinstance(sub, dict):
                    readings = sub.get("readings")
            except Exception:
                readings = None
        return JSONResponse(engine.get_leader_brief(readings=readings), headers={"Cache-Control": "no-store"})

    async def metrics_endpoint(r: Request):
        require_verified_read_auth(r)
        limit = integer(r, "limit", 500, 1, 2000)
        return JSONResponse(engine.get_model_metrics(limit_attempts=limit), headers={"Cache-Control": "no-store"})

    def _require_desktop_fusion_binding(r: Request) -> tuple[dict[str, Any], Any]:
        binding = resolve_scoped_mcp_binding(r)
        app_key = str(binding.get("client_app") or "").strip().lower()
        if app_key not in ("deepseek_harness", "antigravity"):
            raise Problem(403, f"客户端 {app_key or 'unknown'} 未开通桌面原生融合通道")
        broker = getattr(r.app.state, "desktop_fusion", None) or desktop_fusion
        if broker is None:
            raise Problem(503, "桌面原生融合服务未初始化")
        return binding, broker

    async def desktop_status_endpoint(r: Request):
        require_verified_read_auth(r)
        broker = getattr(r.app.state, "desktop_fusion", None) or desktop_fusion
        snap = broker.status_snapshot() if broker is not None else {"heartbeat_ttl_seconds": 45.0, "clients": {}}
        return JSONResponse(snap, headers={"Cache-Control": "no-store"})

    async def desktop_heartbeat_endpoint(r: Request):
        binding, broker = _require_desktop_fusion_binding(r)
        body = await payload(r, V1DesktopHeartbeatInput)
        ok, rec = broker.record_heartbeat(
            client_app=binding["client_app"],
            binding_id=binding["binding_id"],
            plugin_version=body.plugin_version,
            capabilities=body.capabilities,
            active_sessions=body.active_sessions,
            model_id=str(binding.get("model_id") or ""),
            session_id=str(binding.get("session_id") or ""),
        )
        if not ok:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "DESKTOP_HOST_OCCUPIED",
                    "detail": "该客户端已有另一桌面融合宿主在线，禁止抢占活跃绑定",
                },
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse({"ok": True, "client": rec}, headers={"Cache-Control": "no-store"})

    async def desktop_queue_endpoint(r: Request):
        binding, broker = _require_desktop_fusion_binding(r)
        raw_wait = r.query_params.get("wait_seconds", "0")
        try:
            wait_s = max(0.0, min(float(raw_wait), 25.0))
        except ValueError:
            raise Problem(422, "wait_seconds 必须为数字")
        res = await broker.poll_jobs(
            client_app=binding["client_app"],
            binding_id=binding["binding_id"],
            wait_seconds=wait_s,
        )
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    def _record_native_receipt(job, phase):
        return engine.record_desktop_session_receipt(
            task_id=job["task_id"], attempt_id=job["attempt_id"], dispatch_id=job["dispatch_id"],
            external_session_id=job["external_session_id"],
            selected_provider=job.get("acked_selected_provider", ""),
            selected_model=job.get("acked_selected_model", ""),
            selected_effort=job.get("acked_selected_effort", ""), phase=phase,
        )

    async def desktop_ack_endpoint(r: Request):
        binding, broker = _require_desktop_fusion_binding(r)
        body = await payload(r, V1DesktopAckInput)
        ack_args = dict(
            client_app=binding["client_app"], binding_id=binding["binding_id"], dispatch_id=body.dispatch_id,
            external_session_id=body.external_session_id, selected_provider=body.selected_provider,
            selected_model=body.selected_model, selected_effort=body.selected_effort,
        )
        existing_job = broker.get_job(body.dispatch_id)
        if existing_job is None or existing_job["target_binding_id"] != binding["binding_id"]:
            raise Problem(404, "未找到匹配的桌面融合派单任务或绑定不一致")
        if body.recovery_only:
            ack_status, job = broker.recover_ack(**ack_args)
            if ack_status != "IDEMPOTENT":
                if ack_status == "NOT_FOUND":
                    raise Problem(404, "未找到匹配的桌面融合派单任务或绑定不一致")
                code = "ACK_NOT_BOUND" if job is not None and job.get("acked_at") is None else "ACK_CONFLICT"
                return JSONResponse({"ok": False, "code": code, "detail": "无法恢复原始桌面会话 ACK，不允许启动"},
                                    status_code=409)
            # Recover only a missing audit event. A cancelled or expired attempt
            # may still have a valid historical ACK but cannot start again.
            try:
                _record_native_receipt(job, "BOUND")
            except EngineError as exc:
                if exc.code != "INVALID_STATE":
                    raise
            return JSONResponse({"ok": True, "status": ack_status, "dispatch_id": job["dispatch_id"],
                                 "external_session_id": job["external_session_id"], "launch_allowed": False})
        att = engine.get_attempt(existing_job["attempt_id"])
        if (
            att["status"] not in ("QUEUED", "DISPATCHING", "RUNNING")
            or att["cancel_requested"]
            or float(att.get("lease_expires_at") or 0.0) <= engine._now()
        ):
            broker.request_cancel(body.dispatch_id)
            raise Problem(409, "任务已取消或租约已过期，拒绝启动桌面会话")

        ack_status, job = broker.ack_job(**ack_args)
        if ack_status == "NOT_FOUND" or job is None:
            raise Problem(404, "未找到匹配的桌面融合派单任务或绑定不一致")
        if ack_status == "CONFLICT":
            raise Problem(409, "该派单已取消、已完结或绑定了其他桌面会话/运行参数")
        # Durable binding alone is not proof of a submitted prompt or running
        # inference. Replaying after an ambiguous ACK fills a missing audit
        # event without allocating permission to launch again.
        _record_native_receipt(job, "BOUND")
        current = engine.get_attempt(job["attempt_id"])
        active_task = engine.get_task(job["task_id"])
        launch_allowed = (ack_status == "OK" and not current["cancel_requested"]
                          and current["status"] in ("QUEUED", "DISPATCHING", "RUNNING")
                          and active_task["active_attempt_id"] == job["attempt_id"]
                          and (current.get("lease_expires_at") or 0) > engine._now()
                          and broker.may_launch(body.dispatch_id, client_app=binding["client_app"],
                                                binding_id=binding["binding_id"]))
        response = {"ok": launch_allowed, "status": ack_status, "dispatch_id": job["dispatch_id"],
                    "external_session_id": job["external_session_id"], "launch_allowed": launch_allowed}
        if not launch_allowed:
            # Even older plugins which ignore launch_allowed must not treat a
            # successful HTTP duplicate response as authorizing a fresh prompt.
            return JSONResponse({**response, "code": "ACK_REPLAY_ONLY",
                                 "detail": "ACK 仅可用于恢复原执行，不允许再次启动"}, status_code=409)
        return JSONResponse(response)

    async def desktop_accepted_endpoint(r: Request):
        binding, broker = _require_desktop_fusion_binding(r)
        body = await payload(r, V1DesktopAcceptedInput)
        job = broker.get_job(body.dispatch_id)
        if (job is None or job["target_binding_id"] != binding["binding_id"]
                or job["client_app"] != binding["client_app"] or job.get("acked_at") is None
                or job["external_session_id"] != body.external_session_id):
            raise Problem(409, "原生提示词接收回执必须对应已 ACK 的同一会话")
        receipt = _record_native_receipt(job, "ACCEPTED")
        return JSONResponse({"ok": True, "status": receipt["outcome"], "dispatch_id": job["dispatch_id"]})

    async def desktop_complete_endpoint(r: Request):
        from .deepseek_adapter import extract_deepseek_param_evidence

        binding, broker = _require_desktop_fusion_binding(r)
        body = await payload(r, V1DesktopCompleteInput)
        outcome = str(body.outcome or "").strip().upper()
        if outcome not in ("COMPLETED", "FAILED", "CANCELLED", "FAILED_NOT_STARTED"):
            raise Problem(422, "未知的桌面会话完成状态")
        # A local wait timeout, transport interruption or cancellation request is
        # not proof that the native session has stopped.  Legacy clients must
        # upgrade before any acknowledged execution can settle.
        if outcome != "FAILED_NOT_STARTED" and not body.native_stop_confirmed:
            return JSONResponse(
                {"ok": False, "code": "STOP_CONFIRMATION_REQUIRED", "detail": "等待原生会话确认停止，保留派单和预扣"},
                status_code=409,
            )
        completion_key = hashlib.sha256(json.dumps(
            body.model_dump(mode="json"), sort_keys=True, ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        comp_status, job = broker.begin_complete(
            client_app=binding["client_app"],
            binding_id=binding["binding_id"],
            dispatch_id=body.dispatch_id,
            external_session_id=body.external_session_id,
            completion_key=completion_key,
        )
        if comp_status == "NOT_FOUND" or job is None:
            raise Problem(404, "未找到匹配的桌面融合派单任务或绑定不一致")
        if comp_status == "ALREADY_COMPLETED":
            return JSONResponse({"ok": True, "outcome": "ALREADY_COMPLETED", "dispatch_id": job["dispatch_id"]})
        if comp_status == "IN_FLIGHT":
            return JSONResponse({"ok": False, "code": "COMPLETION_IN_FLIGHT", "detail": "完结请求正在处理中，请稍后重试"}, status_code=409)
        if comp_status == "SESSION_MISMATCH":
            return JSONResponse({"ok": False, "code": "SESSION_MISMATCH", "detail": "完结回包的会话 ID 与 ACK 绑定不一致"}, status_code=409)
        if comp_status == "COMPLETION_CONFLICT":
            return JSONResponse({"ok": False, "code": "COMPLETION_CONFLICT", "detail": "完成回包必须原样重试"}, status_code=409)

        is_cancelled_job = comp_status == "PROCEED_CANCELLED"
        tid = job["task_id"]
        aid = job["attempt_id"]
        did = job["dispatch_id"]
        mode = job["mode"]
        ext_sid = str(job.get("external_session_id") or body.external_session_id or "").strip()
        active_dsh_adapter = getattr(r.app.state, "deepseek_adapter", None) or deepseek_adapter
        sessions_dir = getattr(active_dsh_adapter, "sessions_dir", None) if active_dsh_adapter is not None else None
        wt_path = str(job.get("worktree_path") or "").strip()
        repo_ref = str(job.get("repo_ref") or "").strip()

        settled = False
        budget_settled = bool(job.get("budget_settled"))
        try:
            # A non-start result is only valid before ACK; after ACK a native
            # stop proof is required even for cancelled jobs.
            if outcome == "FAILED_NOT_STARTED" and job.get("acked_at") is not None:
                return JSONResponse(
                    {"ok": False, "code": "STOP_CONFIRMATION_REQUIRED", "detail": "已 ACK 的会话不能报告未启动"},
                    status_code=409,
                )
            if outcome != "FAILED_NOT_STARTED" and job.get("acked_at") is None:
                return JSONResponse(
                    {"ok": False, "code": "ACK_REQUIRED", "detail": "完结回包前必须先完成桌面会话 ACK 绑定"},
                    status_code=409,
                )

            broker.lock_completion_payload(did, completion_key)
            # 1. Extract real parameter & cost evidence from local session.v4.jsonl.zstd when present (ZERO raw reasoning!)
            ev = (
                await asyncio.to_thread(extract_deepseek_param_evidence, sessions_dir=sessions_dir, session_id=ext_sid)
                if ext_sid
                else {"evidence_found": False}
            )
            observed_cost = ev.get("observed_cost_cny") if isinstance(ev, dict) else None

            # 2. Settle cash-pool BudgetGate reservation fail-closed
            resv_id = str(job.get("reservation_id") or "").strip()
            if resv_id and not budget_settled and (
                active_dsh_adapter is None or active_dsh_adapter.budget_gate is None
            ):
                engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id=did, source="deepseek_adapter")
                return JSONResponse(
                    {"ok": False, "code": "BUDGET_SETTLEMENT_PENDING", "detail": "预扣结算服务不可用，保留原执行"},
                    status_code=409,
                )
            if resv_id and not budget_settled:
                # NEVER release unstarted_receipt once the job was already ACKed!
                if outcome == "FAILED_NOT_STARTED" and job.get("acked_at") is None and job.get("claim_receipt"):
                    rel_res = active_dsh_adapter.budget_gate.release(
                        resv_id,
                        unstarted_receipt=job["claim_receipt"],
                        reason=body.error_detail or "desktop_not_started",
                    )
                    if not rel_res.get("released"):
                        engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id=did, source="deepseek_adapter")
                        return JSONResponse(
                            {"ok": False, "code": "BUDGET_SETTLEMENT_PENDING", "detail": "预扣释放未确认，已转入对账"},
                            status_code=409,
                        )
                    budget_settled = True
                else:
                    if observed_cost is None and engine.require_attested_quota:
                        # Strict attested mode: never settle unknown cost as 0.0; hold reservation & reconcile!
                        engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id=did, source="deepseek_adapter")
                        return JSONResponse(
                            {"ok": False, "code": "COST_EVIDENCE_MISSING", "detail": "缺少本地会话费用证据，已保留预扣并转入对账"},
                            status_code=409,
                        )
                    commit_res = active_dsh_adapter.budget_gate.commit(
                        resv_id,
                        actual_cost=float(observed_cost) if observed_cost is not None else 0.0,
                    )
                    if not commit_res.get("committed"):
                        engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id=did, source="deepseek_adapter")
                        return JSONResponse(
                            {"ok": False, "code": "BUDGET_SETTLEMENT_PENDING", "detail": "现金预扣结算失败，已保留预扣并转入对账"},
                            status_code=409,
                        )
                    budget_settled = True

            # 3. Record verified parameter evidence & stop confirmation
            if ev.get("evidence_found"):
                obs_model = str(ev.get("observed_model") or "")
                obs_effort = str(ev.get("observed_effort") or "")
                obs_provider = str(ev.get("observed_provider") or "")
                param_ev_ref = str(ev.get("evidence_ref") or "")
            elif not engine.require_attested_quota and job.get("acked_at") is not None:
                # Non-attested offline mode: trust ONLY values locked at ACK time (never forged in /complete)
                obs_model = str(job.get("acked_selected_model") or "")
                obs_effort = str(job.get("acked_selected_effort") or "")
                obs_provider = str(job.get("acked_selected_provider") or "deepseek-account")
                param_ev_ref = f"dsh-desktop://{ext_sid}#ack"
            else:
                obs_model = obs_effort = obs_provider = param_ev_ref = ""

            if obs_model:
                try:
                    engine.record_attempt_param_evidence(
                        attempt_id=aid,
                        dispatch_id=did,
                        observed_model=obs_model,
                        observed_effort=obs_effort or None,
                        observed_provider=obs_provider,
                        evidence_ref=param_ev_ref,
                        source="deepseek_harness_adapter",
                    )
                except EngineError:
                    pass

            # The durable broker denies first prompt without ACK. A scoped
            # never-started result plus a verified release of the original
            # claimed reservation therefore proves no managed turn can be
            # running. Distinguish this from a native idle stop observation.
            verified_not_started = bool(
                outcome == "FAILED_NOT_STARTED" and job.get("acked_at") is None
                and job.get("claim_receipt") and resv_id and budget_settled
            )
            stop_ev = (f"dsh-desktop-no-start://{aid}#reservation-released" if verified_not_started
                       else f"dsh-desktop-exit://{ext_sid or aid}#{outcome.lower()}")
            stop_confirmed = body.native_stop_confirmed or verified_not_started
            try:
                stop_cred = engine.issue_runner_stop_credential(
                    adapter_id="deepseek_harness_adapter",
                    task_id=tid,
                    attempt_id=aid,
                    dispatch_id=did,
                )
                stop_result = engine.record_attempt_stop_confirmation(
                    attempt_id=aid,
                    dispatch_id=did,
                    client_state="STOPPED" if stop_confirmed else "FAILED",
                    evidence_ref=stop_ev,
                    adapter_token=stop_cred["adapter_token"],
                )
                if stop_confirmed and not stop_result.get("confirmed"):
                    return JSONResponse(
                        {"ok": False, "code": "STOP_CONFIRMATION_REQUIRED", "detail": "原生停止证明未记录，等待重试"},
                        status_code=409,
                    )
            except EngineError:
                if stop_confirmed:
                    return JSONResponse(
                        {"ok": False, "code": "STOP_CONFIRMATION_REQUIRED", "detail": "原生停止证明未记录，等待重试"},
                        status_code=409,
                    )

            # A cancel can arrive while evidence is being read or the budget
            # settles.  Re-read the engine as well as the broker before any
            # result submission; the engine rechecks the write-lock scope.
            current = engine.get_attempt(aid)
            is_cancelled_job = (
                is_cancelled_job or bool(current.get("cancel_requested")) or broker.cancel_requested(did)
            )
            # 4. After cancellation, accept stop + budget settlement only.
            if is_cancelled_job:
                if mode == "qa_readonly" and wt_path and orchestrator is not None and repo_ref:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree, repo_ref=repo_ref, worktree_path=wt_path
                    )
                settled = True
                return JSONResponse({"ok": True, "outcome": "CANCELLED_SETTLED", "budget_settled": budget_settled})

            report_id = f"dsh-desktop-{aid}"
            completion = {
                "entrypoint": "deepseek_harness_desktop",
                "external_session_id": ext_sid,
                "outcome": outcome,
                "final_message": body.final_message or "",
                "error_detail": body.error_detail or "",
            }

            if mode == "qa_readonly":
                try:
                    if outcome == "COMPLETED":
                        target_sha = str(job.get("target_commit_sha") or "").strip()
                        try:
                            verdict = parse_codex_qa_verdict(str(body.final_message or ""), target_sha)
                            passed = verdict["verdict"] == "PASS"
                            res = engine.receive_client_report(
                                task_id=tid,
                                attempt_id=aid,
                                dispatch_id=did,
                                report_id=report_id,
                                event_type="QA_PASSED" if passed else "QA_FAILED",
                                payload={
                                    **verdict,
                                    "verdict": "PASSED" if passed else "FAILED",
                                    **({} if passed else {"failure_kind": "candidate"}),
                                    "external_session_id": ext_sid,
                                    "entrypoint": "deepseek_harness_desktop",
                                },
                                commit_sha=verdict["checked_sha"],
                                evidence_ref=stop_ev,
                                source="deepseek_adapter",
                                worktree_manager=orchestrator.worktree_manager if orchestrator else None,
                            )
                            settled = True
                            return JSONResponse({"ok": True, "mode": mode, "result": res})
                        except (ValueError, RecursionError, EngineError) as exc:
                            reason = f"{exc.code}: {exc.detail}" if isinstance(exc, EngineError) else str(exc)
                            engine.pause_qa_review(attempt_id=aid, dispatch_id=did, reason=reason[:500], source="deepseek_adapter")
                            engine.enqueue_pipeline_event(
                                task_id=tid,
                                attempt_id=aid,
                                event_type="PIPELINE_ESCALATED",
                                idempotency_key=f"escalate-desktop-qa-{aid}",
                                payload={"code": "QA_VERDICT_INVALID", "stage": "auto_qa", "reason": reason[:300]},
                            )
                            settled = True
                            return JSONResponse({"ok": False, "mode": mode, "code": "QA_VERDICT_INVALID", "detail": reason[:300]})
                    reason = body.error_detail or f"desktop QA outcome={outcome}"
                    engine.pause_qa_review(attempt_id=aid, dispatch_id=did, reason=reason[:500], source="deepseek_adapter")
                    settled = True
                    return JSONResponse({"ok": False, "mode": mode, "detail": reason[:300]})
                finally:
                    if wt_path and orchestrator is not None and repo_ref:
                        await asyncio.to_thread(
                            orchestrator.cleanup_attempt_worktree, repo_ref=repo_ref, worktree_path=wt_path
                        )

            if mode == "readonly":
                if outcome == "COMPLETED":
                    engine.receive_client_report(
                        task_id=tid,
                        attempt_id=aid,
                        dispatch_id=did,
                        report_id=report_id,
                        event_type="PROGRESS",
                        payload={**completion, "execution_status": "completed_readonly"},
                        evidence_ref=stop_ev,
                        source="deepseek_adapter",
                    )
                    engine.release_readonly_attempt(
                        attempt_id=aid,
                        dispatch_id=did,
                        evidence_ref=stop_ev,
                        source="deepseek_harness_adapter",
                    )
                    settled = True
                    return JSONResponse({"ok": True, "mode": mode, "outcome": "COMPLETED_READONLY"})
                engine.fail_attempt(
                    attempt_id=aid,
                    dispatch_id=did,
                    reason=body.error_detail or f"desktop readonly outcome={outcome}",
                    source="deepseek_adapter",
                )
                settled = True
                return JSONResponse({"ok": False, "mode": mode, "outcome": outcome})

            # mode == "write"
            if outcome != "COMPLETED":
                if outcome == "FAILED_NOT_STARTED" and job.get("acked_at") is None and wt_path and orchestrator is not None and repo_ref:
                    await asyncio.to_thread(
                        orchestrator.cleanup_attempt_worktree, repo_ref=repo_ref, worktree_path=wt_path
                    )
                engine.receive_client_report(
                    task_id=tid,
                    attempt_id=aid,
                    dispatch_id=did,
                    report_id=report_id,
                    event_type="FAILED",
                    payload={**completion, "reason": body.error_detail or f"desktop write outcome={outcome}"},
                    evidence_ref=stop_ev,
                    source="deepseek_adapter",
                )
                settled = True
                return JSONResponse({"ok": False, "mode": mode, "outcome": outcome})

            def _submit_desktop_wt() -> str:
                if orchestrator is None or not wt_path or not job.get("repo_path") or not job.get("base_sha"):
                    raise WorktreeError("WORKTREE_REQUIRED", "DeepSeek desktop write submission requires an isolated worktree")
                return orchestrator.worktree_manager.submit_attempt_worktree(
                    repo_path=Path(job["repo_path"]),
                    worktree_path=wt_path,
                    base_sha=str(job["base_sha"]),
                )

            try:
                submitted = await asyncio.to_thread(
                    engine.submit_deepseek_worktree,
                    task_id=tid,
                    attempt_id=aid,
                    dispatch_id=did,
                    report_id=report_id,
                    submit_fn=_submit_desktop_wt,
                    payload=completion,
                    evidence_ref=stop_ev,
                )
            except (EngineError, WorktreeError, OSError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, EngineError) and exc.code == "INVALID_STATE":
                    # A process can die after committing a report but before
                    # finalizing the broker.  Only an exact already-recorded
                    # submission is a successful replay.  Expiry/cancellation
                    # or a missing report is not evidence of completion.
                    previous = engine.get_attempt(aid)
                    if (previous["status"] in ("SUBMITTED", "VERIFIED", "FAILED", "CANCELLED")
                            and previous.get("commit_sha")):
                        try:
                            replay = engine.receive_client_report(
                                task_id=tid, attempt_id=aid, dispatch_id=did, report_id=report_id,
                                event_type="SUBMITTED", payload=completion, commit_sha=previous["commit_sha"],
                                evidence_ref=stop_ev, source="deepseek_adapter",
                            )
                        except EngineError:
                            replay = None
                        if replay and replay.get("outcome") == "DUPLICATE":
                            settled = True
                            return JSONResponse({"ok": True, "mode": mode, "outcome": "ALREADY_SETTLED"})
                    engine.hold_uncertain_dispatch(attempt_id=aid, dispatch_id=did, source="deepseek_adapter")
                    return JSONResponse(
                        {"ok": False, "code": "COMPLETION_RECONCILIATION_REQUIRED",
                         "detail": "未找到本次已提交的原始回执，已保留对账状态"},
                        status_code=409,
                    )
                engine.receive_client_report(
                    task_id=tid,
                    attempt_id=aid,
                    dispatch_id=did,
                    report_id=report_id,
                    event_type="FAILED",
                    payload={**completion, "reason": str(exc)[:500]},
                    evidence_ref=stop_ev,
                    source="deepseek_adapter",
                )
                settled = True
                return JSONResponse({"ok": False, "mode": mode, "detail": str(exc)[:300]})
            active_sched = getattr(r.app.state, "v1_scheduler", None) or scheduler
            if submitted.get("outcome") == "RECORDED" and (active_sched is None or not active_sched.is_running):
                if orchestrator is not None:
                    await asyncio.to_thread(
                        orchestrator.auto_verify_on_submitted,
                        task_id=tid,
                        attempt_id=aid,
                        report_result={"status": submitted["outcome"], "attempt": submitted["attempt"]},
                        event_type="SUBMITTED",
                    )
            settled = True
            return JSONResponse({"ok": True, "mode": mode, "submitted": submitted})
        finally:
            broker.finish_complete(did, settled=settled, budget_settled=budget_settled, cancelled=is_cancelled_job)

    return [
        *team_plan.routes(engine, require_control_auth, resolve_auth, orchestrator),
        *mcp_readonly.routes(engine, require_leader_or_control_with_binding, _effective_leader_binding_id,
                             resolve_scoped_mcp_binding, idem_regex),
        Route("/api/v1/engine/subscriptions", subscriptions_endpoint, methods=["GET"]),
        Route("/api/v1/engine/overview", overview_endpoint, methods=["GET"]),
        Route("/api/v1/engine/desktop/status", desktop_status_endpoint, methods=["GET"]),
        Route("/api/v1/engine/desktop/heartbeat", desktop_heartbeat_endpoint, methods=["POST"]),
        Route("/api/v1/engine/desktop/queue", desktop_queue_endpoint, methods=["GET"]),
        Route("/api/v1/engine/desktop/ack", desktop_ack_endpoint, methods=["POST"]),
        Route("/api/v1/engine/desktop/accepted", desktop_accepted_endpoint, methods=["POST"]),
        Route("/api/v1/engine/desktop/complete", desktop_complete_endpoint, methods=["POST"]),
        Route("/api/v1/engine/leader/lease", leader_lease_get_endpoint, methods=["GET"]),
        Route("/api/v1/engine/leader/lease/acquire", leader_lease_acquire_endpoint, methods=["POST"]),
        Route("/api/v1/engine/leader/lease/heartbeat", leader_lease_heartbeat_endpoint, methods=["POST"]),
        Route("/api/v1/engine/leader/lease/release", leader_lease_release_endpoint, methods=["POST"]),
        Route("/api/v1/engine/leader/standby-order", leader_standby_order_endpoint, methods=["POST"]),
        Route("/api/v1/engine/leader/brief", leader_brief_endpoint, methods=["GET"]),
        Route("/api/v1/engine/metrics", metrics_endpoint, methods=["GET"]),
        Route("/api/v1/engine/pipeline/outbox", pipeline_outbox_endpoint, methods=["GET"]),
        Route("/api/v1/engine/pipeline/await", pipeline_await_endpoint, methods=["GET"]),
        Route("/api/v1/engine/events/stream", pipeline_events_stream_endpoint, methods=["GET"]),
        Route("/api/v1/engine/settings/deepseek-quota/confirmation", wallet_confirmation,
              methods=["GET", "POST", "DELETE"]),
        Route("/api/v1/engine/settings/deepseek-quota", deepseek_quota_settings_get, methods=["GET"]),
        Route("/api/v1/engine/settings/deepseek-quota", deepseek_quota_settings_post, methods=["POST"]),
        Route("/api/v1/engine/settings/deepseek-quota/refresh", deepseek_quota_settings_refresh, methods=["POST"]),
        Route("/api/v1/engine/settings/deepseek-quota", deepseek_quota_settings_delete, methods=["DELETE"]),
        Route("/api/v1/engine/tasks", tasks_endpoint, methods=["GET", "POST"]),
        Route("/api/v1/engine/tasks/{task_id}", task_detail, methods=["GET", "PATCH"]),
        Route("/api/v1/engine/dispatch", dispatch_endpoint, methods=["POST"]),
        Route("/api/v1/engine/qa/dispatch", qa_dispatch_endpoint, methods=["POST"]),
        Route("/api/v1/engine/reports", client_report_endpoint, methods=["POST"]),
        Route("/api/v1/engine/mcp/reports", mcp_report_endpoint, methods=["POST"]),
        Route("/api/v1/engine/pools/{pool_id}", pool_state_endpoint, methods=["GET"]),
        Route("/api/v1/engine/pools/{pool_id}/sync", pool_sync_endpoint, methods=["POST"]),
        Route("/api/v1/engine/overrides", overrides_endpoint, methods=["GET", "POST"]),
        Route("/api/v1/engine/events", events_endpoint, methods=["GET"]),
        Route("/api/v1/engine/attempts/{attempt_id}/cancel", cancel_attempt_endpoint, methods=["POST"]),
        Route("/api/v1/engine/tasks/{task_id}/approve-merge", approve_merge_endpoint, methods=["POST"]),
        Route("/api/v1/engine/tasks/{task_id}/close", close_task_endpoint, methods=["POST"]),
        Route("/api/v1/engine/tasks/{task_id}/unfreeze", unfreeze_task_endpoint, methods=["POST"]),
        Route("/api/v1/engine/tasks/{task_id}/reopen", reopen_task_endpoint, methods=["POST"]),
        Route("/api/v1/engine/reconcile-timeouts", reconcile_endpoint, methods=["POST"]),
        Route("/api/v1/engine/attempts/{attempt_id}/resolve-reconciliation", resolve_reconciliation_endpoint, methods=["POST"]),
        Route("/api/v1/engine/profiles", profiles_endpoint, methods=["GET"]),
        Route("/api/v1/engine/profiles/{model_id}/toggle", toggle_model_endpoint, methods=["POST"]),
        Route("/api/v1/engine/client-capabilities", client_capabilities_endpoint, methods=["GET"]),
        Route("/api/v1/engine/attempts/{attempt_id}/param-evidence", param_evidence_endpoint, methods=["POST"]),
        Route("/api/v1/engine/attempts/{attempt_id}/stop-confirmation", attempt_stop_confirmation_endpoint, methods=["POST"]),
        Route("/api/v1/engine/tasks/{task_id}/handoffs", task_handoffs_endpoint, methods=["GET", "POST"]),
        Route("/api/v1/engine/handoffs/{handoff_id}/reconcile", handoff_reconcile_endpoint, methods=["POST"]),
        Route("/api/v1/engine/handoffs/{handoff_id}/resume", handoff_resume_endpoint, methods=["POST"]),
        Route("/api/v1/engine/handoffs/{handoff_id}/cancel", handoff_cancel_endpoint, methods=["POST"]),
    ]
