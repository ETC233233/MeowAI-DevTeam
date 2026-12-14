"""Stage-1 E2E orchestration glue reusing WorktreeManager, NeonBridge (8766), and LocalDeterministicVerifier.

Wires the three seams without duplicating control-engine state:
1. 8770 dispatch -> prepare isolated detached Git Worktree via WorktreeManager -> persist workspace_path.
2. 8770 dispatch -> bind a private L3 session (if conversation_id given) and forward dispatch to 8766 bridge.
3. 8766 / 8770 SUBMITTED report -> automatically run LocalDeterministicVerifier.verify_and_record on the same attempt.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Mapping

import httpx

from .engine import EngineError, V1ControlEngine
from .verifier import LocalDeterministicVerifier
from .worktree import WorktreeError, WorktreeManager


def load_repo_map(explicit: Mapping[str, Path | str] | None = None) -> dict[str, Path]:
    """Load repo_ref -> local repository Path mapping from explicit config and optional MEOW_V1_REPO_MAP env."""
    mapping: dict[str, Path] = {}
    env_raw = os.environ.get("MEOW_V1_REPO_MAP", "").strip()
    if env_raw:
        try:
            parsed = json.loads(env_raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                        mapping[k.strip().lower()] = Path(v.strip()).resolve()
        except json.JSONDecodeError:
            pass
    if explicit:
        for k, v in explicit.items():
            key = str(k).strip().lower()
            if key and v:
                mapping[key] = Path(v).resolve()
    return mapping


class V1Orchestrator:
    """Reusable orchestration wiring for 8770 dispatch and 8766/8770 report auto-verification."""

    def __init__(
        self,
        engine: V1ControlEngine,
        *,
        worktrees_root: Path | str,
        evidence_root: Path | str,
        repo_paths: Mapping[str, Path | str] | None = None,
        bridge_url: str | None = None,
        bridge_leader_token: str | None = None,
        transport=None,
        allowed_commands: Mapping[str, tuple[str, ...]] | None = None,
        verifier_timeout_seconds: float = 120.0,
    ) -> None:
        self.engine = engine
        self.worktrees_root = Path(worktrees_root).resolve()
        self.evidence_root = Path(evidence_root).resolve()
        self.repo_map = load_repo_map(repo_paths)
        self.bridge_url = bridge_url.rstrip("/") if bridge_url else None
        self.bridge_leader_token = bridge_leader_token or None
        self.transport = transport

        self.worktree_manager = WorktreeManager(self.worktrees_root / "attempts")
        self.verifier = LocalDeterministicVerifier(
            verifier_workspaces_root=self.worktrees_root / "verifier",
            evidence_root=self.evidence_root,
            allowed_commands=allowed_commands,
            timeout_seconds=verifier_timeout_seconds,
        )

    def resolve_repo_path(self, repo_ref: str) -> Path | None:
        key = (repo_ref or "").strip().lower()
        if not key:
            return None
        mapped = self.repo_map.get(key)
        if mapped is not None and mapped.is_dir():
            return mapped
        return None

    def prepare_worktree_for_attempt(
        self,
        *,
        task: dict[str, Any],
        attempt: dict[str, Any],
        checkout_sha: str | None = None,
    ) -> dict[str, Any] | None:
        """Create an isolated detached Git Worktree if repo_ref is configured and a base/target SHA is set."""
        if attempt.get("workspace_path"):
            return None
        base_sha = str(checkout_sha or task.get("base_sha") or "").strip()
        repo_path = self.resolve_repo_path(str(task.get("repo_ref") or ""))
        if not base_sha or repo_path is None:
            return None

        try:
            prepared = self.worktree_manager.prepare_attempt_worktree(
                repo_path=repo_path,
                base_sha=base_sha,
                task_id=task["task_id"],
                attempt_id=attempt["attempt_id"],
            )
        except WorktreeError as exc:
            raise EngineError(409, exc.code, exc.detail) from exc

        updated_att = self.engine.set_attempt_workspace(
            attempt_id=attempt["attempt_id"],
            dispatch_id=attempt["dispatch_id"],
            workspace_path=str(prepared.worktree_path),
            base_sha=prepared.base_sha,
            source="worktree_manager",
        )
        return {
            "attempt": updated_att,
            "repo_path": str(repo_path),
            "worktree_path": str(prepared.worktree_path),
            "base_sha": prepared.base_sha,
            "detached": prepared.detached,
            "clean": prepared.clean,
        }

    def cleanup_attempt_worktree(self, *, repo_ref: str, worktree_path: str | None) -> None:
        if not worktree_path:
            return
        repo_path = self.resolve_repo_path(repo_ref)
        if repo_path is None:
            return
        try:
            self.worktree_manager.cleanup_worktree(repo_path=repo_path, worktree_path=Path(worktree_path))
        except WorktreeError:
            pass

    async def forward_dispatch_to_bridge(
        self,
        *,
        task: dict[str, Any],
        attempt: dict[str, Any],
        conversation_id: str | None = None,
        session_id: str | None = None,
        dispatch_mode: str = "dev",
        target_commit_sha: str = "",
    ) -> dict[str, Any] | None:
        """Bind a private L3 session (when conversation_id is supplied) and forward dispatch to 8766 bridge."""
        conv = (conversation_id or "").strip()
        sid = (session_id or attempt.get("session_id") or "").strip()
        if not conv:
            return None  # a session reference in a handoff is not permission to wake that client
        if sid:
            raise EngineError(403, "SESSION_MISMATCH", "需要由桥为本次派单重新绑定独立会话")
        if not self.bridge_url or not self.bridge_leader_token:
            raise EngineError(503, "BRIDGE_UNAVAILABLE", "8770 未配置 8766 桥接地址或 Leader 令牌")

        headers = {
            "Authorization": f"Bearer {self.bridge_leader_token}",
            "Origin": self.bridge_url,
        }
        try:
            async with httpx.AsyncClient(
                base_url=self.bridge_url,
                headers=headers,
                timeout=45.0,
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                b_res = await client.post(
                    "/api/v1/bridge/sessions/bind",
                    json={
                        "conversation_id": conv,
                        "requested_model": attempt["model_id"],
                        "requested_effort": attempt["effort"],
                        "provider_account_ref": "google-ai-pro",
                        "ttl_seconds": 1800,
                    },
                )
                b_data = b_res.json() if b_res.content else {}
                if b_res.status_code != 201:
                    raise EngineError(
                        b_res.status_code,
                        str(b_data.get("code") or "BRIDGE_BIND_FAILED"),
                        str(b_data.get("detail") or f"8766 session bind failed (HTTP {b_res.status_code})"),
                    )
                sid = str(b_data["session_id"])
                bound_meta = {k: b_data[k] for k in (
                    "session_id", "external_session_ref", "trust_level", "requested_model", "requested_effort",
                    "verified_model", "verified_effort", "token_expires_at") if k in b_data}

                d_res = await client.post(
                    "/api/v1/bridge/dispatch",
                    json={
                        "task_id": task["task_id"],
                        "attempt_id": attempt["attempt_id"],
                        "dispatch_id": attempt["dispatch_id"],
                        "objective": task["objective"],
                        "workspace_ref": str(attempt.get("workspace_path") or ""),
                        "base_sha": str(task.get("base_sha") or ""),
                        "model": attempt["model_id"],
                        "effort": attempt["effort"],
                        "session_id": sid,
                        "dispatch_mode": dispatch_mode,
                        "target_commit_sha": target_commit_sha,
                    },
                )
                d_data = d_res.json() if d_res.content else {}
                if d_res.status_code not in (200, 201):
                    raise EngineError(
                        d_res.status_code,
                        str(d_data.get("code") or "BRIDGE_DISPATCH_FAILED"),
                        str(d_data.get("detail") or f"8766 dispatch failed (HTTP {d_res.status_code})"),
                    )
                out: dict[str, Any] = {
                    "bridge_url": self.bridge_url,
                    "dispatch": {k: d_data[k] for k in (
                        "status", "dispatch_mode", "model", "task_id", "attempt_id", "dispatch_id",
                        "session_id", "external_session_ref", "trust_level", "verified_model", "verified_effort"
                    ) if k in d_data},
                }
                out["session"] = bound_meta
                return out
        except EngineError:
            raise
        except httpx.HTTPError as exc:
            raise EngineError(503, "BRIDGE_UNAVAILABLE", f"连接 8766 桥接服务失败：{exc}") from exc

    async def rework_once(self, task_id: str, qa_id: str) -> dict:
        """Only a newly recorded Hub rejection can re-enter normal admission.
        No startup worker, blind retry, per-task override or replacement executor.
        """
        from . import team_plan

        attempt = None
        sending = False
        try:
            dev, conversation, kind = self.engine.rework_context(task_id, qa_id)
            task = self.engine.get_task(task_id)
            req = team_plan.PlanInput(task_id=task_id, kind=kind, mode="manual", model=dev["model_id"])
            await self.engine.refresh_for_dispatch(dev["model_id"])
            plan = team_plan.plan(self.engine, task, req)
            if (plan["stage"] != "execute" or plan["model"] != dev["model_id"]
                    or plan["blockers"] or team_plan.runtime_blocks(self.engine, task, self, plan)):
                raise EngineError(409, "REWORK_NOT_ADMITTED", "额度、会话或执行环境未就绪")
            result = self.engine.dispatch_attempt(
                actor="scheduler", task_id=task_id, dispatch_id="rework-" + qa_id,
                rework_from=qa_id, task_kind=kind, model=dev["model_id"], effort=dev["effort"],
                client_entrypoint=dev["client_entrypoint"],
            )
            if result["outcome"] != "ACCEPTED":
                return {"status": "ALREADY_ACCEPTED"}
            attempt = result["attempt"]
            prepared = await asyncio.to_thread(
                self.prepare_worktree_for_attempt, task=task, attempt=attempt, checkout_sha=dev["commit_sha"],
            )
            if not prepared or not prepared["clean"] or prepared["base_sha"] != dev["commit_sha"]:
                raise EngineError(409, "WORKTREE_MISMATCH", "返工工作区不匹配")
            attempt = prepared["attempt"]
            pool = self.engine.get_pool_state(attempt["pool_id"])
            if (pool["effective_availability"] != "AVAILABLE" or pool["in_use_slots"] > pool["effective_max_slots"]):
                raise EngineError(409, "QUOTA_NOT_READY", "额度复核不通过")
            sending = True
            bridge = await self.forward_dispatch_to_bridge(task=task, attempt=attempt, conversation_id=conversation)
            if not bridge or bridge["dispatch"].get("status") != "ACCEPTED":
                raise EngineError(503, "DISPATCH_UNCERTAIN", "执行回执不明")
            return {"status": "ACCEPTED", "attempt_id": attempt["attempt_id"], "dispatch_id": attempt["dispatch_id"]}
        except Exception as exc:
            # Rejection already committed. Never resend on partial failure.
            code = exc.code if isinstance(exc, EngineError) else "REWORK_UNAVAILABLE"
            if attempt:
                ids = dict(attempt_id=attempt["attempt_id"], dispatch_id=attempt["dispatch_id"], source="scheduler")
                if sending:
                    self.engine.hold_uncertain_dispatch(**ids)
                else:
                    self.engine.fail_attempt(reason=code, **ids)
            with self.engine._tx() as conn:
                self.engine._append_event(conn, task_id=task_id, attempt_id=qa_id, source="scheduler",
                                          event_type="rework.paused", payload_summary={"code": code})
            return {"status": "RECONCILING" if sending else "PAUSED", "code": code}

    def auto_verify_on_submitted(
        self,
        *,
        task_id: str,
        attempt_id: str,
        report_result: dict[str, Any],
        event_type: str,
    ) -> dict[str, Any] | None:
        """Automatically run LocalDeterministicVerifier when a SUBMITTED report is newly RECORDED."""
        if str(event_type or "").strip().upper() != "SUBMITTED":
            return None
        if report_result.get("status") != "RECORDED":
            return None

        task = self.engine.get_task(task_id)
        repo_path = self.resolve_repo_path(str(task.get("repo_ref") or ""))
        in_scope = list(task.get("in_scope_paths") or [])
        out_scope = list(task.get("out_of_scope_paths") or [])
        if repo_path is None or not task.get("base_sha") or not task.get("verify_cmd_id"):
            if in_scope or out_scope:
                with self.engine._attempt_lock(attempt_id):
                    att = self.engine.get_attempt(attempt_id)
                    if att["status"] != "SUBMITTED":
                        return None
                    fail_ev = self.evidence_root / task_id / attempt_id / "scope-violation.json"
                    fail_ev.parent.mkdir(parents=True, exist_ok=True)
                    summary = "SCOPE_VIOLATION: missing repo_path, base_sha, or verify_cmd_id required for scope guard"
                    fail_ev.write_text(
                        json.dumps({"code": "SCOPE_VIOLATION", "detail": summary}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    att_sha = str(att.get("commit_sha") or "").strip()
                    if att_sha:
                        recorded = self.engine.record_verification(
                            actor="verifier",
                            task_id=task_id,
                            attempt_id=attempt_id,
                            commit_sha=att_sha,
                            verify_cmd_id=str(task.get("verify_cmd_id") or "scope_guard"),
                            exit_code=2,
                            evidence_ref=str(fail_ev),
                            log_summary=summary,
                        )
                        t_status = recorded["task"]["status"]
                        a_status = recorded["attempt"]["status"]
                    else:
                        failed_att = self.engine.fail_attempt(
                            attempt_id=attempt_id,
                            dispatch_id=str(att.get("dispatch_id") or ""),
                            reason=summary,
                            source="verifier",
                        )
                        t_status = self.engine.get_task(task_id)["status"]
                        a_status = failed_att["status"]
                    return {
                        "exit_code": 2,
                        "commit_sha": att_sha,
                        "evidence_ref": str(fail_ev),
                        "log_path": str(fail_ev),
                        "log_summary": summary,
                        "task_status": t_status,
                        "attempt_status": a_status,
                    }
            return None

        with self.engine._attempt_lock(attempt_id):
            att = self.engine.get_attempt(attempt_id)
            if att["status"] != "SUBMITTED":
                return None

            if in_scope or out_scope:
                from .scheduler import check_commit_scope

                if not att.get("commit_sha"):
                    ok, violations, changed = False, ["missing commit_sha required for scope guard"], []
                else:
                    ok, violations, changed = check_commit_scope(
                        repo_path=repo_path,
                        base_sha=str(task["base_sha"]),
                        commit_sha=str(att["commit_sha"]),
                        in_scope_paths=in_scope,
                        out_of_scope_paths=out_scope,
                    )
                if not ok:
                    fail_ev = self.evidence_root / task_id / attempt_id / "scope-violation.json"
                    fail_ev.parent.mkdir(parents=True, exist_ok=True)
                    fail_ev.write_text(
                        json.dumps(
                            {
                                "code": "SCOPE_VIOLATION",
                                "violations": violations,
                                "changed_files": changed,
                                "in_scope_paths": in_scope,
                                "out_of_scope_paths": out_scope,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    summary = ("SCOPE_VIOLATION: " + "; ".join(violations))[:500]
                    att_sha = str(att.get("commit_sha") or "").strip()
                    if att_sha:
                        recorded = self.engine.record_verification(
                            actor="verifier",
                            task_id=task_id,
                            attempt_id=attempt_id,
                            commit_sha=att_sha,
                            verify_cmd_id=str(task["verify_cmd_id"]),
                            exit_code=2,
                            evidence_ref=str(fail_ev),
                            log_summary=summary,
                        )
                        t_status = recorded["task"]["status"]
                        a_status = recorded["attempt"]["status"]
                    else:
                        failed_att = self.engine.fail_attempt(
                            attempt_id=attempt_id,
                            dispatch_id=str(att.get("dispatch_id") or ""),
                            reason=summary,
                            source="verifier",
                        )
                        t_status = self.engine.get_task(task_id)["status"]
                        a_status = failed_att["status"]
                    return {
                        "exit_code": 2,
                        "commit_sha": att_sha,
                        "evidence_ref": str(fail_ev),
                        "log_path": str(fail_ev),
                        "log_summary": summary,
                        "task_status": t_status,
                        "attempt_status": a_status,
                    }

            try:
                recorded = self.verifier.verify_and_record(
                    engine=self.engine,
                    repo_path=repo_path,
                    task_id=task_id,
                    attempt_id=attempt_id,
                )
            except WorktreeError as exc:
                att = self.engine.get_attempt(attempt_id)
                fail_ev = self.evidence_root / task_id / attempt_id / "worktree-error.json"
                fail_ev.parent.mkdir(parents=True, exist_ok=True)
                fail_ev.write_text(
                    json.dumps({"code": exc.code, "detail": exc.detail}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                recorded = self.engine.record_verification(
                    actor="verifier",
                    task_id=task_id,
                    attempt_id=attempt_id,
                    commit_sha=str(att.get("commit_sha") or "invalid"),
                    verify_cmd_id=str(task["verify_cmd_id"]),
                    exit_code=2,
                    evidence_ref=str(fail_ev),
                    log_summary=f"{exc.code}: {exc.detail}",
                )
                return {
                    "exit_code": 2,
                    "commit_sha": str(att.get("commit_sha") or ""),
                    "evidence_ref": str(fail_ev),
                    "log_path": str(fail_ev),
                    "log_summary": f"{exc.code}: {exc.detail}",
                    "task_status": recorded["task"]["status"],
                    "attempt_status": recorded["attempt"]["status"],
                }

        ver = recorded["verification"]
        return {
            "exit_code": ver.exit_code,
            "commit_sha": ver.commit_sha,
            "evidence_ref": ver.evidence_ref,
            "log_path": ver.log_path,
            "log_summary": ver.log_summary,
            "duration_seconds": ver.duration_seconds,
            "task_status": recorded["task"]["status"],
            "attempt_status": recorded["attempt"]["status"],
        }
