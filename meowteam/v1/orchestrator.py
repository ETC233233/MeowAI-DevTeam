"""Stage-1 E2E orchestration glue reusing WorktreeManager, NeonBridge (8766), and LocalDeterministicVerifier.

Wires the three seams without duplicating control-engine state:
1. 8770 dispatch -> prepare isolated detached Git Worktree via WorktreeManager -> persist workspace_path.
2. 8770 dispatch -> bind L2+ session (if conversation_id given) and forward dispatch to 8766 bridge.
3. 8766 / 8770 SUBMITTED report -> automatically run LocalDeterministicVerifier.verify_and_record on the same attempt.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

import httpx

from ..private_directory import protect_directory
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
        session_token: str | None = None,
        dispatch_mode: str = "dev",
        target_commit_sha: str = "",
    ) -> dict[str, Any] | None:
        """Bind an L2+ session (when conversation_id is supplied) and forward dispatch to 8766 bridge."""
        conv = (conversation_id or "").strip()
        sid = (session_id or attempt.get("session_id") or "").strip()
        stok = (session_token or "").strip()
        if not conv and not (sid and stok):
            return None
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
                bound_meta: dict[str, Any] | None = None
                if conv and not (sid and stok):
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
                    stok = str(b_data["session_token"])
                    bound_meta = {k: v for k, v in b_data.items() if k != "session_token"}

                token_dir = self.worktrees_root / "session-tokens"
                protect_directory(token_dir)
                token_file = token_dir / f"{attempt['attempt_id']}.token"
                token_file.write_text(stok, encoding="utf-8")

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
                        "session_token": stok,
                        "report_url": f"{self.bridge_url}/api/v1/bridge/report",
                        "session_token_file": str(token_file),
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
                    "dispatch": d_data,
                }
                if bound_meta is not None:
                    out["session"] = bound_meta
                    out["session_token"] = stok
                return out
        except EngineError:
            raise
        except httpx.HTTPError as exc:
            raise EngineError(503, "BRIDGE_UNAVAILABLE", f"连接 8766 桥接服务失败：{exc}") from exc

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
        if repo_path is None or not task.get("base_sha") or not task.get("verify_cmd_id"):
            return None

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
