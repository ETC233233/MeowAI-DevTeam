"""Local deterministic Verifier for MeowAI V1 (S1-03).

Guarantees:
- Executes ONLY whitelisted verification commands (`shell=False`, zero arbitrary shell injection).
- Always checks out the exact reported commit SHA into a fresh detached verification worktree
  (never trusts the agent's working tree and never modifies the user's working tree).
- Never pushes to remotes and never writes directly to the tasks/attempts SQLite tables.
- Records durable exit code, stdout/stderr logs, commit SHA, and structured evidence JSON.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Mapping
from uuid import uuid4

from .engine import EngineError, V1ControlEngine
from .worktree import WorktreeError, WorktreeManager, _safe_segment


def default_whitelisted_commands() -> dict[str, tuple[str, ...]]:
    """Default Stage-1 whitelisted verification commands (argv tuples, shell=False)."""
    return {
        "test_resource_filters": (sys.executable, "tools/test_resource_filters.py"),
        "platform_unit_tests": (sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"),
    }


@dataclass(frozen=True)
class VerificationResult:
    task_id: str
    attempt_id: str
    commit_sha: str
    base_sha: str
    verify_cmd_id: str
    argv: tuple[str, ...]
    exit_code: int
    duration_seconds: float
    evidence_ref: str
    log_path: str
    log_summary: str
    verified_at: str


class LocalDeterministicVerifier:
    """Runs whitelisted offline verification commands against an exact candidate commit SHA."""

    def __init__(
        self,
        *,
        verifier_workspaces_root: Path | str,
        evidence_root: Path | str,
        allowed_commands: Mapping[str, tuple[str, ...]] | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        self.worktree_manager = WorktreeManager(verifier_workspaces_root)
        self.evidence_root = Path(evidence_root).resolve()
        self.allowed_commands: dict[str, tuple[str, ...]] = {
            str(k): tuple(str(arg) for arg in v)
            for k, v in (allowed_commands or default_whitelisted_commands()).items()
        }
        self.timeout_seconds = float(timeout_seconds)

    def verify_commit(
        self,
        *,
        repo_path: Path | str,
        base_sha: str,
        commit_sha: str,
        verify_cmd_id: str,
        task_id: str,
        attempt_id: str,
        attempt_worktree_path: Path | str | None = None,
    ) -> VerificationResult:
        cmd_id = verify_cmd_id.strip()
        if cmd_id not in self.allowed_commands:
            raise WorktreeError("UNSUPPORTED_VERIFY_CMD", f"verify_cmd_id not in allowlist: {verify_cmd_id!r}")
        argv = self.allowed_commands[cmd_id]

        repo = Path(repo_path).resolve()
        resolved_base = self.worktree_manager.resolve_commit(repo, base_sha)
        resolved_sha = self.worktree_manager.resolve_commit(repo, commit_sha)

        # Confirm candidate SHA descends from base_sha (and matches attempt worktree HEAD if provided).
        if attempt_worktree_path is not None:
            self.worktree_manager.inspect_candidate_commit(
                repo_path=repo,
                worktree_path=attempt_worktree_path,
                base_sha=resolved_base,
                candidate_sha=resolved_sha,
            )
        else:
            anc = self.worktree_manager._run_git(
                repo, "merge-base", "--is-ancestor", resolved_base, resolved_sha, check=False
            )
            if anc.returncode != 0:
                raise WorktreeError(
                    "COMMIT_NOT_DESCENDANT",
                    f"candidate SHA {resolved_sha} is not a descendant of base SHA {resolved_base}",
                )

        task_id = _safe_segment(task_id, "task_id")
        attempt_id = _safe_segment(attempt_id, "attempt_id")
        run_token = "verify-" + uuid4().hex
        prepared = self.worktree_manager.prepare_attempt_worktree(
            repo_path=repo,
            base_sha=resolved_sha,
            task_id=task_id,
            attempt_id=run_token,
        )

        started = time.monotonic()
        timed_out = False
        stdout_text = ""
        stderr_text = ""
        exit_code = -1
        try:
            # The checked-out program must not inherit Hub or provider credentials.
            allowed = {"path", "systemroot", "windir", "comspec", "temp", "tmp", "lang",
                       "lc_all", "pathext", "userprofile", "home", "localappdata", "appdata"}
            env = {k: v for k, v in os.environ.items() if k.lower() in allowed}
            env["PYTHONUNBUFFERED"] = "1"
            try:
                proc = subprocess.run(
                    list(argv),
                    cwd=str(prepared.worktree_path),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout_seconds,
                    shell=False,
                    stdin=subprocess.DEVNULL,
                )
                exit_code = int(proc.returncode)
                stdout_text = proc.stdout or ""
                stderr_text = proc.stderr or ""
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                exit_code = 124
                stdout_text = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
                stderr_text = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
                stderr_text += f"\n[verifier] command timed out after {self.timeout_seconds}s\n"
        finally:
            self.worktree_manager.cleanup_worktree(repo_path=repo, worktree_path=prepared.worktree_path)

        duration = round(time.monotonic() - started, 3)
        verified_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")

        ev_dir = self.evidence_root / task_id / attempt_id / f"{resolved_sha[:12]}-{uuid4().hex[:6]}"
        ev_dir.mkdir(parents=True, exist_ok=True)
        log_file = ev_dir / "verifier.log"
        log_body = (
            f"=== MeowAI Deterministic Verifier ===\n"
            f"task_id: {task_id}\n"
            f"attempt_id: {attempt_id}\n"
            f"base_sha: {resolved_base}\n"
            f"commit_sha: {resolved_sha}\n"
            f"verify_cmd_id: {cmd_id}\n"
            f"argv: {list(argv)}\n"
            f"exit_code: {exit_code}\n"
            f"timed_out: {timed_out}\n"
            f"duration_seconds: {duration}\n"
            f"verified_at: {verified_at}\n"
            f"\n--- STDOUT ---\n{stdout_text}\n"
            f"\n--- STDERR ---\n{stderr_text}\n"
        )
        log_file.write_text(log_body, encoding="utf-8")

        tail_lines = [line.strip() for line in (stderr_text + "\n" + stdout_text).splitlines() if line.strip()][-4:]
        summary = " | ".join(tail_lines)[:400] if tail_lines else f"exit_code={exit_code}"

        evidence_file = ev_dir / "evidence.json"
        evidence_payload = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "base_sha": resolved_base,
            "commit_sha": resolved_sha,
            "verify_cmd_id": cmd_id,
            "argv": list(argv),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_seconds": duration,
            "verified_at": verified_at,
            "log_path": str(log_file),
            "log_summary": summary,
        }
        evidence_file.write_text(json.dumps(evidence_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        return VerificationResult(
            task_id=task_id,
            attempt_id=attempt_id,
            commit_sha=resolved_sha,
            base_sha=resolved_base,
            verify_cmd_id=cmd_id,
            argv=argv,
            exit_code=exit_code,
            duration_seconds=duration,
            evidence_ref=str(evidence_file),
            log_path=str(log_file),
            log_summary=summary,
            verified_at=verified_at,
        )

    def verify_and_record(
        self,
        *,
        engine: V1ControlEngine,
        repo_path: Path | str,
        task_id: str,
        attempt_id: str,
    ) -> dict:
        """Engine integration hook: verifies a SUBMITTED attempt and submits evidence to V1ControlEngine."""
        task = engine.get_task(task_id)
        attempt = engine.get_attempt(attempt_id)
        if attempt["task_id"] != task_id:
            raise EngineError(409, "INVALID_STATE", "attempt does not belong to task")
        if attempt["status"] != "SUBMITTED":
            raise EngineError(409, "INVALID_STATE", f"attempt status is {attempt['status']}, expected SUBMITTED")
        if not attempt["commit_sha"]:
            raise EngineError(422, "INVALID_REQUEST", "submitted attempt missing commit_sha")
        if not task["base_sha"] or not task["verify_cmd_id"]:
            raise EngineError(422, "INVALID_REQUEST", "task must declare base_sha and verify_cmd_id for verification")

        result = self.verify_commit(
            repo_path=repo_path,
            base_sha=task["base_sha"],
            commit_sha=attempt["commit_sha"],
            verify_cmd_id=task["verify_cmd_id"],
            task_id=task_id,
            attempt_id=attempt_id,
            attempt_worktree_path=attempt.get("workspace_path"),
        )
        recorded = engine.record_verification(
            actor="verifier",
            task_id=task_id,
            attempt_id=attempt_id,
            commit_sha=result.commit_sha,
            verify_cmd_id=result.verify_cmd_id,
            exit_code=result.exit_code,
            evidence_ref=result.evidence_ref,
            log_summary=result.log_summary,
        )
        return {**recorded, "verification": result}
