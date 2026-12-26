"""Resident event-driven pipeline scheduler for MeowAI DevTeam 1.1 (P0-2).

Consumes transactional rows from SQLite `pipeline_outbox`, enforces path scope
guards (`in_scope_paths` / `out_of_scope_paths`), runs deterministic
verification, auto-dispatches pre-approved independent QA (with mandatory fresh
quota re-check), performs bounded auto-rework with effort escalation on
code/test/QA defects, fuses to `PIPELINE_ESCALATED`, streams SSE events, and
wakes `await_tasks` / `v1_await_pipeline` waiters immediately.

Hard safety invariant: NEVER auto-merges into `main` or approves Owner gates.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import fnmatch
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Awaitable, Callable

from .engine import EngineError, V1ControlEngine
from .profiles import ModelProfile, effort_rank

logger = logging.getLogger("meowteam.v1.scheduler")

EFFORT_LADDER: tuple[str, ...] = ("low", "medium", "high")

_NON_REASONING_MARKERS: tuple[str, ...] = (
    "QUOTA",
    "AUTH",
    "TIMEOUT",
    "TIMED OUT",
    "VERIFIER_EXIT_124",
    "OFFLINE",
    "WORKTREE",
    "SCOPE_VIOLATION",
    "GATE_BLOCKED",
    "DISPATCH_UNCERTAIN",
    "BRIDGE_UNAVAILABLE",
    "MODEL_PAUSED",
    "SLOT_BUSY",
    "ADAPTER_UNAVAILABLE",
    "WORKSPACE_REQUIRED",
    "EXECUTION_ADMISSION",
)


def _norm_rel_path(path_str: str) -> str:
    cleaned = str(path_str or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _path_matches_rule(rel_path: str, rule: str) -> bool:
    norm_path = _norm_rel_path(rel_path)
    norm_rule = _norm_rel_path(rule)
    if not norm_path or not norm_rule:
        return False
    if any(ch in norm_rule for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(norm_path, norm_rule)
    return norm_path == norm_rule or norm_path.startswith(norm_rule + "/")


def check_commit_scope(
    *,
    repo_path: Path,
    base_sha: str,
    commit_sha: str,
    in_scope_paths: list[str],
    out_of_scope_paths: list[str],
) -> tuple[bool, list[str], list[str]]:
    """Inspect changed files between base_sha and commit_sha against scope rules.

    Fails closed if git diff fails or any file falls outside `in_scope_paths` or
    inside `out_of_scope_paths`.
    """
    clean_in = [_norm_rel_path(p) for p in (in_scope_paths or []) if _norm_rel_path(p)]
    clean_out = [_norm_rel_path(p) for p in (out_of_scope_paths or []) if _norm_rel_path(p)]
    if not clean_in and not clean_out:
        return True, [], []

    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "diff", "--name-status", "-z", "-M", "-C", base_sha, commit_sha],
            capture_output=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [f"git diff scope check failed: {exc}"], []

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()[:300]
        return False, [f"git diff returned {proc.returncode}: {err}"], []

    tokens = [tok.decode("utf-8", errors="surrogateescape") for tok in proc.stdout.split(b"\x00") if tok]
    changed: list[str] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if status and status[0] in ("R", "C"):
            if idx + 1 >= len(tokens):
                return False, [f"malformed git diff -z rename/copy entry: {status}"], changed
            src_path = _norm_rel_path(tokens[idx])
            dst_path = _norm_rel_path(tokens[idx + 1])
            idx += 2
            if src_path:
                changed.append(src_path)
            if dst_path:
                changed.append(dst_path)
        else:
            if idx >= len(tokens):
                return False, [f"malformed git diff -z status entry: {status}"], changed
            path_item = _norm_rel_path(tokens[idx])
            idx += 1
            if path_item:
                changed.append(path_item)

    violations: list[str] = []
    for rel in changed:
        if clean_in and not any(_path_matches_rule(rel, rule) for rule in clean_in):
            violations.append(f"outside in_scope_paths: {rel}")
        if clean_out and any(_path_matches_rule(rel, rule) for rule in clean_out):
            violations.append(f"matched forbidden out_of_scope_paths: {rel}")
    return (len(violations) == 0), violations, changed


def escalate_effort(current_effort: str | None, profile: ModelProfile | None = None) -> str:
    """Bump effort by at most one step up to `high`, strictly clamping ALL efforts (including xhigh/max) to ceiling."""
    cur = str(current_effort or "medium").strip().lower()
    if cur in EFFORT_LADDER:
        idx = EFFORT_LADDER.index(cur)
        target = EFFORT_LADDER[min(idx + 1, len(EFFORT_LADDER) - 1)]
    else:
        # Historical xhigh/max: preserve unless ceiling forces clamping downward
        idx = len(EFFORT_LADDER) - 1
        target = cur

    if profile is not None and profile.supported_efforts:
        supported = [e.strip().lower() for e in profile.supported_efforts]
        ceiling = (profile.max_effort_ceiling or supported[-1]).strip().lower()
        ceiling_rk = effort_rank(ceiling)
        allowed = [e for e in supported if effort_rank(e) <= ceiling_rk] or [supported[0]]
        if target in allowed:
            return target
        if effort_rank(target) > ceiling_rk:
            return max(allowed, key=effort_rank)
        for cand in EFFORT_LADDER[idx:]:
            if cand in allowed:
                return cand
        return cur if cur in allowed else max(allowed, key=effort_rank)
    return target


def is_non_reasoning_failure(code_or_reason: str | None) -> bool:
    text = str(code_or_reason or "").upper()
    return any(marker in text for marker in _NON_REASONING_MARKERS)


_STATIC_TOAST_PS_SCRIPT = (
    "$raw = [Console]::In.ReadToEnd(); "
    "$data = $raw | ConvertFrom-Json; "
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
    "$t = [System.Security.SecurityElement]::Escape([string]$data.title); "
    "$m = [System.Security.SecurityElement]::Escape([string]$data.message); "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">' + $t + '</text><text id=\"2\">' + $m + '</text></binding></visual></toast>'); "
    "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('MeowAI DevTeam').Show($toast)"
)


def send_windows_toast_nonblocking(*, title: str, message: str, url: str = "") -> None:
    """Best-effort, non-blocking Windows desktop notification using static script + JSON stdin."""
    if sys.platform != "win32":
        return

    safe_title = str(title or "MeowAI DevTeam").replace("\r", " ").replace("\n", " ")[:120]
    safe_msg = str(message or "").replace("\r", " ").replace("\n", " ")[:220]
    if url:
        safe_msg = f"{safe_msg} ({url})"[:240]
    stdin_payload = json.dumps({"title": safe_title, "message": safe_msg}, ensure_ascii=False)

    def _fire() -> None:
        try:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", _STATIC_TOAST_PS_SCRIPT],
                input=stdin_payload,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=8.0,
                check=False,
            )
        except Exception:
            pass

    threading.Thread(target=_fire, name="meowai-toast", daemon=True).start()


AutoQaDispatcher = Callable[..., Awaitable[dict[str, Any]]]
AutoReworkDispatcher = Callable[..., Awaitable[dict[str, Any]]]


class PipelineScheduler:
    """Resident event-driven outbox processor + SSE broadcaster + instant awaiter."""

    def __init__(
        self,
        engine: V1ControlEngine,
        *,
        orchestrator: Any = None,
        auto_qa_dispatcher: AutoQaDispatcher | None = None,
        auto_rework_dispatcher: AutoReworkDispatcher | None = None,
        fallback_poll_seconds: float = 3.0,
        stale_processing_seconds: float = 120.0,
        enable_toast: bool = False,
        hub_port: int = 8770,
    ) -> None:
        self.engine = engine
        self.orchestrator = orchestrator
        self.auto_qa_dispatcher = auto_qa_dispatcher
        self.auto_rework_dispatcher = auto_rework_dispatcher
        self.fallback_poll_seconds = max(0.05, float(fallback_poll_seconds))
        self.stale_processing_seconds = max(5.0, float(stale_processing_seconds))
        self.enable_toast = bool(enable_toast)
        self.hub_port = int(hub_port)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._running = False
        self._sse_queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._task_waiters: dict[str, set[asyncio.Event]] = {}
        self._global_waiters: set[asyncio.Event] = set()
        self._listener_registered = False

    @property
    def is_running(self) -> bool:
        return self._running and self._runner_task is not None and not self._runner_task.done()

    def start(self, *, reclaim_on_startup: bool = True) -> None:
        if self.is_running:
            return
        self._loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        if not self._listener_registered:
            self.engine.add_state_listener(self._on_engine_notification)
            self._listener_registered = True
        if reclaim_on_startup:
            reclaimed = self.engine.reclaim_stale_processing_outbox(stale_after_seconds=0.0)
            if reclaimed:
                logger.info("PipelineScheduler reclaimed %d interrupted outbox item(s) on startup.", len(reclaimed))
        self._running = True
        self._wake_event.set()
        self._runner_task = asyncio.create_task(self._run_loop(), name="meowai-v1-pipeline-scheduler")

    async def stop(self) -> None:
        self._running = False
        if self._listener_registered:
            self.engine.remove_state_listener(self._on_engine_notification)
            self._listener_registered = False
        if self._wake_event is not None:
            self._wake_event.set()
        if self._runner_task is not None:
            self._runner_task.cancel()
            await asyncio.gather(self._runner_task, return_exceptions=True)
            self._runner_task = None
        for q in list(self._sse_queues):
            try:
                q.put_nowait({"kind": "shutdown"})
            except asyncio.QueueFull:
                pass

    def _on_engine_notification(self, note: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._dispatch_notification_on_loop, note)
        except RuntimeError:
            pass

    def _dispatch_notification_on_loop(self, note: dict[str, Any]) -> None:
        if self._wake_event is not None:
            self._wake_event.set()
        task_id = note.get("task_id")
        if task_id:
            for ev in list(self._task_waiters.get(str(task_id), ())):
                ev.set()
        for ev in list(self._global_waiters):
            ev.set()
        self._broadcast_sse(note)

    def _broadcast_sse(self, event: dict[str, Any]) -> None:
        enriched = {
            **event,
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        for q in list(self._sse_queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(enriched)
            except asyncio.QueueFull:
                pass

    def subscribe_sse(self, *, maxsize: int = 128) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._sse_queues.add(q)
        return q

    def unsubscribe_sse(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._sse_queues.discard(q)

    async def _run_loop(self) -> None:
        last_reclaim = time.monotonic()
        while self._running:
            try:
                if self._wake_event is not None:
                    self._wake_event.clear()
                processed = await self.process_once(limit=10)
                now_mono = time.monotonic()
                if now_mono - last_reclaim >= self.stale_processing_seconds:
                    last_reclaim = now_mono
                    reclaimed = await asyncio.to_thread(
                        self.engine.reclaim_stale_processing_outbox,
                        stale_after_seconds=self.stale_processing_seconds,
                    )
                    if reclaimed:
                        processed += len(reclaimed)
                if processed > 0:
                    continue
                if self._wake_event is not None:
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=self.fallback_poll_seconds)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(self.fallback_poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("PipelineScheduler iteration failed")
                await asyncio.sleep(min(self.fallback_poll_seconds, 1.0))

    async def process_once(self, *, limit: int = 10) -> int:
        items = await asyncio.to_thread(self.engine.claim_pending_outbox, limit=limit)
        for item in items:
            await self._handle_outbox_item(item)
        return len(items)

    async def _handle_outbox_item(self, item: dict[str, Any]) -> None:
        outbox_id = str(item["outbox_id"])
        event_type = str(item["event_type"])
        claim_version = int(item.get("claim_version") or 0)
        try:
            if event_type == "ATTEMPT_SUBMITTED":
                await self._handle_attempt_submitted(item)
            elif event_type == "VERIFY_PASSED":
                await self._handle_verify_passed(item)
            elif event_type in ("VERIFY_FAILED", "QA_FAILED"):
                await self._handle_failure_rework_or_escalate(item)
            elif event_type in ("QA_PASSED", "PIPELINE_ESCALATED"):
                await self._handle_terminal_notification(item)
            else:
                logger.warning("Unknown outbox event_type=%s id=%s; marking done", event_type, outbox_id)
            await asyncio.to_thread(self.engine.mark_outbox_done, outbox_id, claim_version=claim_version)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Failed processing outbox_id=%s event_type=%s", outbox_id, event_type)
            await asyncio.to_thread(
                self.engine.mark_outbox_retry,
                outbox_id,
                error=f"{type(exc).__name__}: {exc}",
                delay_seconds=min(self.fallback_poll_seconds, 3.0),
                max_retries=5,
                claim_version=claim_version,
            )

    def _record_scope_violation(
        self,
        *,
        task: dict[str, Any],
        attempt: dict[str, Any],
        violations: list[str],
        changed_files: list[str],
    ) -> dict[str, Any]:
        task_id = str(task["task_id"])
        attempt_id = str(attempt["attempt_id"])
        ev_root = getattr(self.orchestrator, "evidence_root", None)
        if ev_root is not None:
            ev_path = Path(ev_root) / task_id / attempt_id / "scope-violation.json"
            ev_path.parent.mkdir(parents=True, exist_ok=True)
            ev_path.write_text(
                json.dumps(
                    {
                        "code": "SCOPE_VIOLATION",
                        "violations": violations,
                        "changed_files": changed_files,
                        "in_scope_paths": task.get("in_scope_paths") or [],
                        "out_of_scope_paths": task.get("out_of_scope_paths") or [],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            evidence_ref = str(ev_path)
        else:
            evidence_ref = f"scope-violation://{task_id}/{attempt_id}"

        att_sha = str(attempt.get("commit_sha") or "").strip()
        if att_sha:
            recorded = self.engine.record_verification(
                actor="verifier",
                task_id=task_id,
                attempt_id=attempt_id,
                commit_sha=att_sha,
                verify_cmd_id=str(task.get("verify_cmd_id") or "scope_guard"),
                exit_code=2,
                evidence_ref=evidence_ref,
                log_summary=("SCOPE_VIOLATION: " + "; ".join(violations))[:500],
            )
        else:
            recorded = self.engine.fail_attempt(
                attempt_id=attempt_id,
                dispatch_id=str(attempt.get("dispatch_id") or ""),
                reason=("SCOPE_VIOLATION: " + "; ".join(violations))[:500],
                source="verifier",
            )
        self.engine.enqueue_pipeline_event(
            task_id=task_id,
            attempt_id=attempt_id,
            event_type="PIPELINE_ESCALATED",
            idempotency_key=f"escalate-scope-{attempt_id}",
            payload={
                "code": "SCOPE_VIOLATION",
                "stage": "scope_guard",
                "reason": "提交改动超出允许路径范围: " + "; ".join(violations)[:300],
                "violations": violations,
                "changed_files": changed_files,
                "evidence_ref": evidence_ref,
            },
        )
        return recorded

    async def _handle_attempt_submitted(self, item: dict[str, Any]) -> None:
        task_id = str(item["task_id"])
        attempt_id = str(item.get("attempt_id") or "")
        if not attempt_id:
            return
        attempt = await asyncio.to_thread(self.engine.get_attempt, attempt_id)
        if attempt["status"] != "SUBMITTED":
            # Already verified inline, failed, or cancelled -> idempotent no-op
            return
        task = await asyncio.to_thread(self.engine.get_task, task_id)
        in_scope = list(task.get("in_scope_paths") or [])
        out_scope = list(task.get("out_of_scope_paths") or [])
        commit_sha = str(attempt.get("commit_sha") or "")
        base_sha = str(task.get("base_sha") or "")
        if in_scope or out_scope:
            repo_path = (
                self.orchestrator.resolve_repo_path(str(task.get("repo_ref") or ""))
                if self.orchestrator is not None
                else None
            )
            if repo_path is None or not commit_sha or not base_sha:
                await asyncio.to_thread(
                    self._record_scope_violation,
                    task=task,
                    attempt=attempt,
                    violations=["missing repo_path, base_sha, or commit_sha required for scope guard"],
                    changed_files=[],
                )
                return
            ok, violations, changed = await asyncio.to_thread(
                check_commit_scope,
                repo_path=repo_path,
                base_sha=base_sha,
                commit_sha=commit_sha,
                in_scope_paths=in_scope,
                out_of_scope_paths=out_scope,
            )
            if not ok:
                await asyncio.to_thread(
                    self._record_scope_violation,
                    task=task,
                    attempt=attempt,
                    violations=violations,
                    changed_files=changed,
                )
                return

        if self.orchestrator is not None:
            await asyncio.to_thread(
                self.orchestrator.auto_verify_on_submitted,
                task_id=task_id,
                attempt_id=attempt_id,
                report_result={"status": "RECORDED", "attempt": attempt},
                event_type="SUBMITTED",
            )

    async def _handle_verify_passed(self, item: dict[str, Any]) -> None:
        task_id = str(item["task_id"])
        attempt_id = str(item.get("attempt_id") or "")
        payload = item.get("payload") or {}
        task = await asyncio.to_thread(self.engine.get_task, task_id)
        if task["status"] != "VERIFIED":
            return
        reviewer = str(task.get("preapproved_reviewer_model") or "").strip()
        if not reviewer:
            return
        if task.get("active_attempt_id") is not None:
            return
        review = await asyncio.to_thread(self.engine.review_constraints, task)
        if review.get("passed"):
            return
        if self.auto_qa_dispatcher is None:
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-no-qa-dispatcher-{attempt_id or task_id}",
                payload={
                    "code": "QA_DISPATCHER_UNAVAILABLE",
                    "stage": "auto_qa",
                    "reason": f"未配置自动 QA 派发回调，无法自动派发复核者 {reviewer}",
                },
            )
            return

        # Mandatory fresh quota re-check before auto-dispatching QA
        await self.engine.refresh_for_dispatch(reviewer)

        target_sha = str(payload.get("commit_sha") or task.get("verified_commit_sha") or "")
        reviewer_effort = str(task.get("preapproved_reviewer_effort") or "").strip().lower() or None
        dispatch_id = f"auto-qa-{attempt_id or target_sha[:12]}"
        try:
            qa_res = await self.auto_qa_dispatcher(
                task=task,
                attempt_id=attempt_id,
                commit_sha=target_sha,
                reviewer_model=reviewer,
                reviewer_effort=reviewer_effort,
                dispatch_id=dispatch_id,
            )
        except EngineError as exc:
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-qa-err-{attempt_id or task_id}-{exc.code}",
                payload={
                    "code": exc.code,
                    "stage": "auto_qa",
                    "reviewer_model": reviewer,
                    "reason": f"自动派发独立复核被阻止 ({exc.code}): {exc.detail}",
                },
            )
            return

        if isinstance(qa_res, dict) and qa_res.get("escalated"):
            code = str(qa_res.get("code") or "QA_BLOCKED")
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-qa-blocked-{attempt_id or task_id}-{code}",
                payload={
                    "code": code,
                    "stage": "auto_qa",
                    "reviewer_model": reviewer,
                    "reason": str(qa_res.get("detail") or f"自动派发独立复核受阻 ({code})"),
                },
            )

    def _find_rework_dev_attempt(
        self, *, task: dict[str, Any], trigger_event: str, failed_attempt_id: str, payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        attempts = self.engine.list_attempts(task_id=str(task["task_id"]))
        if trigger_event == "VERIFY_FAILED":
            for att in attempts:
                if att["attempt_id"] == failed_attempt_id:
                    return att
            return None

        reviewed_id = str(
            (payload.get("model_verification") or {}).get("reviewed_attempt_id")
            or task.get("verified_attempt_id")
            or ""
        ).strip()
        if reviewed_id:
            for att in attempts:
                if att["attempt_id"] == reviewed_id:
                    return att
        # list_attempts returns newest-first (DESC); pick newest non-QA dev attempt
        for att in attempts:
            if att["attempt_id"] != failed_attempt_id and att["status"] not in ("QA_PASSED", "QA_FAILED", "QA_PAUSED"):
                return att
        return None

    async def _handle_failure_rework_or_escalate(self, item: dict[str, Any]) -> None:
        task_id = str(item["task_id"])
        failed_attempt_id = str(item.get("attempt_id") or "")
        event_type = str(item["event_type"])
        payload = item.get("payload") or {}
        task = await asyncio.to_thread(self.engine.get_task, task_id)
        if task["status"] in ("MERGED", "CLOSED"):
            return
        if task.get("active_attempt_id") is not None:
            # Another attempt (e.g., synchronous legacy rework_once) is already active
            return

        # Check if scope violation or non-reasoning failure already escalated or should escalate immediately
        evidence_ref = str(payload.get("evidence_ref") or "")
        log_summary = str(payload.get("log_summary") or "")
        if (
            "scope-violation" in evidence_ref
            or "worktree-error" in evidence_ref
            or "SCOPE_VIOLATION" in log_summary.upper()
            or "WORKTREE_ERROR" in log_summary.upper()
        ):
            is_scope = "scope-violation" in evidence_ref or "SCOPE_VIOLATION" in log_summary.upper()
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=(
                    f"escalate-scope-{failed_attempt_id}"
                    if is_scope
                    else f"escalate-nonreasoning-{failed_attempt_id}"
                ),
                payload={
                    "code": "SCOPE_VIOLATION" if is_scope else "WORKTREE_ERROR",
                    "stage": event_type.lower(),
                    "reason": f"非代码推理类失败 ({log_summary or evidence_ref})，跳过自动返工并升级裁决"[:300],
                },
            )
            return

        reason_hint = str(payload.get("code") or payload.get("reason") or "")
        exit_code = payload.get("exit_code")
        if exit_code == 124 or (reason_hint and is_non_reasoning_failure(reason_hint)):
            is_ver_timeout = exit_code == 124 or "VERIFIER_EXIT_124" in reason_hint.upper()
            err_code = "VERIFIER_TIMEOUT" if is_ver_timeout else "INFRA_OR_POLICY_FAILURE"
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-infra-{failed_attempt_id}",
                payload={
                    "code": err_code,
                    "stage": event_type.lower(),
                    "reason": f"非推理类错误不触发自动升档返工: {(reason_hint or f'exit_code={exit_code}')[:240]}",
                },
            )
            return

        max_reworks = int(task.get("max_auto_reworks") or 0)
        has_preapproved_pipeline = bool(str(task.get("preapproved_reviewer_model") or "").strip())
        if max_reworks <= 0:
            if has_preapproved_pipeline:
                await asyncio.to_thread(
                    self.engine.enqueue_pipeline_event,
                    task_id=task_id,
                    attempt_id=failed_attempt_id or None,
                    event_type="PIPELINE_ESCALATED",
                    idempotency_key=f"escalate-norework-{failed_attempt_id}",
                    payload={
                        "code": "AUTO_REWORK_DISABLED",
                        "stage": event_type.lower(),
                        "reason": f"{event_type} 发生且任务未开启自动返工，等待 Leader/Owner 裁决",
                    },
                )
            return

        dev_attempt = await asyncio.to_thread(
            self._find_rework_dev_attempt,
            task=task,
            trigger_event=event_type,
            failed_attempt_id=failed_attempt_id,
            payload=payload,
        )
        if dev_attempt is None:
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-nodev-{failed_attempt_id}",
                payload={
                    "code": "DEV_ATTEMPT_NOT_FOUND",
                    "stage": "auto_rework",
                    "reason": "未找到可返工的原执行尝试，已升级等待裁决",
                },
            )
            return

        if self.auto_rework_dispatcher is None:
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-no-rework-dispatcher-{failed_attempt_id}",
                payload={
                    "code": "REWORK_DISPATCHER_UNAVAILABLE",
                    "stage": "auto_rework",
                    "reason": "未配置自动返工派发回调，已升级等待裁决",
                },
            )
            return

        dev_model = str(dev_attempt["model_id"])
        profile = self.engine.profiles.get(dev_model)
        next_effort = escalate_effort(str(dev_attempt.get("effort") or "medium"), profile)
        dispatch_id = f"auto-rework-{failed_attempt_id or task_id}"

        await self.engine.refresh_for_dispatch(dev_model)

        allowed, new_count, max_count = await asyncio.to_thread(
            self.engine.reserve_auto_rework, task_id, failed_attempt_id
        )
        if not allowed:
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-fuse-{failed_attempt_id}",
                payload={
                    "code": "REWORK_FUSE_TRIPPED",
                    "stage": event_type.lower(),
                    "auto_rework_count": new_count,
                    "max_auto_reworks": max_count,
                    "reason": f"自动返工已达上限 ({new_count}/{max_count})，熔断挂起等待 Leader/Owner 裁决",
                },
            )
            return

        try:
            rw_res = await self.auto_rework_dispatcher(
                task=task,
                failed_attempt_id=failed_attempt_id,
                dev_attempt=dev_attempt,
                trigger_event=event_type,
                trigger_payload=payload,
                next_effort=next_effort,
                rework_index=new_count,
                dispatch_id=dispatch_id,
            )
        except EngineError as exc:
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-rework-err-{failed_attempt_id}-{exc.code}",
                payload={
                    "code": exc.code,
                    "stage": "auto_rework",
                    "model_id": dev_model,
                    "effort": next_effort,
                    "reason": f"自动返工派发被阻止 ({exc.code}): {exc.detail}",
                },
            )
            return

        if isinstance(rw_res, dict) and rw_res.get("escalated"):
            code = str(rw_res.get("code") or "REWORK_BLOCKED")
            await asyncio.to_thread(
                self.engine.enqueue_pipeline_event,
                task_id=task_id,
                attempt_id=failed_attempt_id or None,
                event_type="PIPELINE_ESCALATED",
                idempotency_key=f"escalate-rework-blocked-{failed_attempt_id}-{code}",
                payload={
                    "code": code,
                    "stage": "auto_rework",
                    "model_id": dev_model,
                    "effort": next_effort,
                    "reason": str(rw_res.get("detail") or f"自动返工派发受阻 ({code})"),
                },
            )

    async def _handle_terminal_notification(self, item: dict[str, Any]) -> None:
        task_id = str(item["task_id"])
        event_type = str(item["event_type"])
        payload = item.get("payload") or {}
        task = await asyncio.to_thread(self.engine.get_task, task_id)
        self._broadcast_sse(
            {
                "kind": "pipeline_terminal",
                "event_type": event_type,
                "task_id": task_id,
                "attempt_id": item.get("attempt_id"),
                "task_status": task["status"],
                "objective": task["objective"],
                "payload": payload,
            }
        )
        if self.enable_toast:
            url = f"http://127.0.0.1:{self.hub_port}/#task/{task_id}"
            if event_type == "QA_PASSED":
                send_windows_toast_nonblocking(
                    title="MeowAI · 单测+复核双绿，待合并",
                    message=str(task["objective"]),
                    url=url,
                )
            elif event_type == "PIPELINE_ESCALATED":
                reason = str(payload.get("reason") or payload.get("code") or "需要人工裁决")
                send_windows_toast_nonblocking(
                    title="MeowAI · 流水线升级待裁决",
                    message=f"{task['objective']} — {reason}",
                    url=url,
                )

    # ------------------------------------------------------- Instant Await

    def inspect_task_settlement(self, task_id: str) -> tuple[bool, str, dict[str, Any]]:
        """Check whether a task has reached a settled / actionable pipeline state."""
        task = self.engine.get_task(task_id)
        pending_outbox = self.engine.has_pending_outbox(task_id)
        attempts = self.engine.list_attempts(task_id=task_id)
        # list_attempts() is ordered DESC (newest first)
        latest_attempt = attempts[0] if attempts else None
        active_id = task.get("active_attempt_id")
        active_attempt = None
        if active_id:
            for att in attempts:
                if att["attempt_id"] == active_id:
                    active_attempt = att
                    break
            if active_attempt is None:
                try:
                    active_attempt = self.engine.get_attempt(str(active_id))
                except EngineError:
                    active_attempt = None
        review = self.engine.review_constraints(task)
        events = self.engine.list_events(task_id=task_id, limit=30, latest=True)

        summary: dict[str, Any] = {
            "task_id": task_id,
            "objective": task["objective"],
            "task_status": task["status"],
            "lane": task.get("lane", "L1_STANDARD"),
            "active_attempt_id": active_id,
            "verified_commit_sha": task.get("verified_commit_sha"),
            "verified_evidence_ref": task.get("verified_evidence_ref"),
            "auto_rework_count": task.get("auto_rework_count", 0),
            "max_auto_reworks": task.get("max_auto_reworks", 0),
            "pending_outbox": pending_outbox,
            "review": review,
            "latest_attempt": {
                "attempt_id": latest_attempt["attempt_id"],
                "model_id": latest_attempt["model_id"],
                "effort": latest_attempt["effort"],
                "status": latest_attempt["status"],
                "commit_sha": latest_attempt.get("commit_sha"),
                "evidence_ref": latest_attempt.get("evidence_ref"),
            }
            if latest_attempt
            else None,
        }

        if task["status"] in ("MERGED", "CLOSED"):
            summary["settled_reason"] = task["status"]
            return True, str(task["status"]), summary

        if self.is_running and pending_outbox:
            summary["settled_reason"] = "OUTBOX_PENDING"
            return False, "OUTBOX_PENDING", summary

        # Check for pipeline.escalated after the latest attempt.dispatched / qa.dispatched
        latest_dispatch_seq = 0
        latest_escalated: dict[str, Any] | None = None
        for ev in events:
            if ev["event_type"] in ("attempt.dispatched", "qa.dispatched") and int(ev["seq"]) > latest_dispatch_seq:
                latest_dispatch_seq = int(ev["seq"])
            if ev["event_type"] == "pipeline.escalated":
                if latest_escalated is None or int(ev["seq"]) > int(latest_escalated["seq"]):
                    latest_escalated = ev
        has_fresh_escalation = latest_escalated is not None and int(latest_escalated["seq"]) > latest_dispatch_seq
        if has_fresh_escalation and (latest_escalated.get("payload_summary") or {}).get("code") == "OUTBOX_DEAD_LETTER":
            summary["settled_reason"] = "PIPELINE_ESCALATED"
            summary["escalation"] = latest_escalated.get("payload_summary") or {}
            return True, "PIPELINE_ESCALATED", summary

        if active_id is not None:
            if active_attempt is not None and active_attempt["status"] == "RECONCILING":
                summary["settled_reason"] = "RECONCILING"
                return True, "RECONCILING", summary
            summary["settled_reason"] = "IN_FLIGHT"
            return False, "IN_FLIGHT", summary

        if has_fresh_escalation and latest_escalated is not None:
            summary["settled_reason"] = "PIPELINE_ESCALATED"
            summary["escalation"] = latest_escalated.get("payload_summary") or {}
            return True, "PIPELINE_ESCALATED", summary

        if task["status"] == "VERIFIED" and review.get("passed"):
            summary["settled_reason"] = "QA_PASSED"
            return True, "QA_PASSED", summary

        if task["status"] == "VERIFIED" and not str(task.get("preapproved_reviewer_model") or "").strip():
            summary["settled_reason"] = "VERIFIED"
            return True, "VERIFIED", summary

        if latest_attempt is not None and latest_attempt["status"] in ("COMPLETED_READONLY", "FAILED", "CANCELLED"):
            reason = str(latest_attempt["status"])
            if reason == "CANCELLED" and latest_attempt["failure_reason"] == "readonly_completed_slot_released":
                reason = "COMPLETED_READONLY"
            summary["settled_reason"] = reason
            return True, reason, summary

        summary["settled_reason"] = "WAITING"
        return False, "WAITING", summary

    async def await_tasks(
        self,
        task_ids: list[str],
        *,
        timeout_s: float = 300.0,
        wait_all: bool = False,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        """Suspend with zero polling until one (or all) tasks reach a settled state."""
        clean_ids = [t.strip() for t in task_ids if isinstance(t, str) and t.strip()]
        if not clean_ids:
            raise EngineError(422, "INVALID_REQUEST", "task_ids must be a non-empty list")

        # Validate tasks exist upfront
        for tid in clean_ids:
            await asyncio.to_thread(self.engine.get_task, tid)

        wait_ev = asyncio.Event()
        for tid in clean_ids:
            self._task_waiters.setdefault(tid, set()).add(wait_ev)

        ephemeral_listener = False
        if not self._listener_registered:
            self._loop = asyncio.get_running_loop()
            self.engine.add_state_listener(self._on_engine_notification)
            self._listener_registered = True
            ephemeral_listener = True

        deadline = time.monotonic() + max(0.05, float(timeout_s))
        try:
            while True:
                if is_disconnected is not None and await is_disconnected():
                    return {
                        "timed_out": True,
                        "disconnected": True,
                        "settled_task_ids": [],
                        "tasks": {},
                    }
                wait_ev.clear()
                results: dict[str, dict[str, Any]] = {}
                settled_ids: list[str] = []
                for tid in clean_ids:
                    is_settled, _, info = await asyncio.to_thread(self.inspect_task_settlement, tid)
                    results[tid] = info
                    if is_settled:
                        settled_ids.append(tid)

                done = (len(settled_ids) == len(clean_ids)) if wait_all else (len(settled_ids) > 0)
                if done:
                    return {
                        "timed_out": False,
                        "settled_task_ids": settled_ids,
                        "tasks": results,
                    }

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {
                        "timed_out": True,
                        "settled_task_ids": settled_ids,
                        "tasks": results,
                    }
                step_wait = min(remaining, 1.0 if is_disconnected is not None else 5.0)
                try:
                    await asyncio.wait_for(wait_ev.wait(), timeout=step_wait)
                except asyncio.TimeoutError:
                    pass
        finally:
            for tid in clean_ids:
                bucket = self._task_waiters.get(tid)
                if bucket is not None:
                    bucket.discard(wait_ev)
                    if not bucket:
                        self._task_waiters.pop(tid, None)
            if ephemeral_listener:
                self.engine.remove_state_listener(self._on_engine_notification)
                self._listener_registered = False
