"""Native Desktop Client Fusion Broker for MeowAI 1.2+.

Instead of spawning isolated headless CLI subshells with separate auth/config,
this broker lets running native desktop clients (starting with DeepSeek Harness
Desktop via its Cordis plugin, and extensible to Antigravity Sidecar) connect
directly to 8770 over authenticated loopback HTTP:

1. Desktop plugin heartbeats (`POST /api/v1/engine/desktop/heartbeat`) using
   its Owner-issued scoped MCP binding token (never raw Owner token).
2. When 8770 dispatches a task / auto-rework / auto-QA to that client, 8770
   still enforces ALL quota/BudgetGate reservations and creates the isolated
   Git Worktree, then pushes a structured job into this broker.
3. Desktop plugin long-polls (`GET /api/v1/engine/desktop/queue?wait_seconds=20`)
   and immediately wakes via `asyncio.Event`, creates a native session inside the
   running desktop app bound to the Worktree, sets model/effort & sandbox preset,
   and sends `POST /api/v1/engine/desktop/ack` with `external_session_id`.
4. On turn completion (or failure), the plugin calls
   `POST /api/v1/engine/desktop/complete` with clean assistant output (zero raw
   reasoning), feeding directly back into 8770's Outbox -> auto-verify -> auto-QA
   -> Owner merge pipeline.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import threading
import time
from typing import Any, Callable


class DesktopFusionBroker:
    """Thread-safe + asyncio.Event broker connecting 8770 to native desktop client plugins."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        heartbeat_ttl_seconds: float = 45.0,
    ) -> None:
        self._clock = clock or time.time
        self._heartbeat_ttl = float(heartbeat_ttl_seconds)
        self._lock = threading.RLock()
        # client_app -> {binding_id, plugin_version, capabilities, active_sessions, last_heartbeat_at, session_id, model_id}
        self._clients: dict[str, dict[str, Any]] = {}
        # dispatch_id -> job dict
        self._jobs: dict[str, dict[str, Any]] = {}
        # client_app -> list of (dispatch_id, external_session_id) cancel notifications
        self._pending_cancels: dict[str, list[dict[str, str]]] = {}
        # client_app -> set of (loop, asyncio.Event) waiting long-pollers
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}

    def _now(self) -> float:
        return float(self._clock())

    def _wake_waiters(self, client_app: str) -> None:
        with self._lock:
            waiters = list(self._waiters.get(client_app, ()))
        for loop, ev in waiters:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def record_heartbeat(
        self,
        *,
        client_app: str,
        binding_id: str,
        plugin_version: str = "1.0",
        capabilities: list[str] | None = None,
        active_sessions: list[str] | None = None,
        model_id: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            rec = {
                "client_app": app_key,
                "binding_id": str(binding_id or "").strip(),
                "plugin_version": str(plugin_version or "1.0").strip()[:64],
                "capabilities": [str(c).strip() for c in (capabilities or []) if str(c).strip()][:20],
                "active_sessions": [str(s).strip() for s in (active_sessions or []) if str(s).strip()][:20],
                "model_id": str(model_id or "").strip()[:64],
                "session_id": str(session_id or "").strip()[:128],
                "last_heartbeat_at": now,
                "expires_at": now + self._heartbeat_ttl,
            }
            self._clients[app_key] = rec
            return deepcopy(rec)

    def is_online(self, client_app: str) -> bool:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            rec = self._clients.get(app_key)
            return bool(rec and float(rec.get("expires_at") or 0.0) > now)

    def active_client(self, client_app: str) -> dict[str, Any] | None:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            rec = self._clients.get(app_key)
            if not rec or float(rec.get("expires_at") or 0.0) <= now:
                return None
            return deepcopy(rec)

    def status_snapshot(self) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            clients_out: dict[str, Any] = {}
            for app_key, rec in sorted(self._clients.items()):
                online = float(rec.get("expires_at") or 0.0) > now
                queued = sum(
                    1 for j in self._jobs.values()
                    if j["client_app"] == app_key and j["state"] in ("QUEUED", "ACKED")
                )
                clients_out[app_key] = {
                    "online": online,
                    "binding_id": rec["binding_id"],
                    "plugin_version": rec["plugin_version"],
                    "capabilities": list(rec["capabilities"]),
                    "active_sessions_count": len(rec["active_sessions"]),
                    "last_heartbeat_at": rec["last_heartbeat_at"],
                    "expires_at": rec["expires_at"],
                    "pending_jobs": queued,
                }
            return {
                "heartbeat_ttl_seconds": self._heartbeat_ttl,
                "clients": clients_out,
            }

    def enqueue_job(
        self,
        *,
        client_app: str,
        task_id: str,
        attempt_id: str,
        dispatch_id: str,
        mode: str,
        title: str,
        prompt: str,
        worktree_path: str,
        model_id: str,
        effort: str,
        permission_preset: str,
        provider: str = "deepseek-account",
        dsh_model: str = "deepseek-flash",
        timeout_ms: int = 900_000,
        repo_ref: str = "",
        repo_path: str = "",
        base_sha: str = "",
        target_commit_sha: str = "",
        reservation_id: str = "",
        claim_receipt: str = "",
        override_id: str | None = None,
        resume_session_id: str = "",
    ) -> dict[str, Any]:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            existing = self._jobs.get(dispatch_id)
            if existing is not None:
                return deepcopy(existing)
            client_rec = self._clients.get(app_key)
            target_binding = str(client_rec["binding_id"]) if client_rec else ""
            job = {
                "dispatch_id": dispatch_id,
                "client_app": app_key,
                "target_binding_id": target_binding,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "mode": mode,  # "write" | "qa_readonly" | "readonly"
                "title": title[:160],
                "prompt": prompt,
                "worktree_path": worktree_path,
                "model_id": model_id,
                "effort": effort,
                "permission_preset": permission_preset,  # "read-only" | "workspace-write"
                "provider": provider,
                "dsh_model": dsh_model,
                "timeout_ms": int(timeout_ms),
                "repo_ref": repo_ref,
                "repo_path": repo_path,
                "base_sha": base_sha,
                "target_commit_sha": target_commit_sha,
                "reservation_id": reservation_id,
                "claim_receipt": claim_receipt,
                "override_id": override_id,
                "resume_session_id": resume_session_id,
                "state": "QUEUED",
                "external_session_id": "",
                "created_at": now,
                "acked_at": None,
                "completed_at": None,
            }
            self._jobs[dispatch_id] = job
            out = deepcopy(job)
        self._wake_waiters(app_key)
        return out

    def _public_job_view(self, job: dict[str, Any]) -> dict[str, Any]:
        return {
            "dispatch_id": job["dispatch_id"],
            "task_id": job["task_id"],
            "attempt_id": job["attempt_id"],
            "mode": job["mode"],
            "title": job["title"],
            "prompt": job["prompt"],
            "worktree_path": job["worktree_path"],
            "model_id": job["model_id"],
            "effort": job["effort"],
            "permission_preset": job["permission_preset"],
            "provider": job["provider"],
            "dsh_model": job["dsh_model"],
            "timeout_ms": job["timeout_ms"],
            "resume_session_id": job["resume_session_id"],
        }

    def _collect_poll_payload(self, app_key: str, binding_id: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        with self._lock:
            jobs = [
                self._public_job_view(j)
                for j in self._jobs.values()
                if j["client_app"] == app_key
                and j["state"] == "QUEUED"
                and (not j["target_binding_id"] or j["target_binding_id"] == binding_id)
            ]
            cancels = list(self._pending_cancels.pop(app_key, []))
        return jobs, cancels

    async def poll_jobs(
        self,
        *,
        client_app: str,
        binding_id: str,
        wait_seconds: float = 0.0,
    ) -> dict[str, Any]:
        app_key = str(client_app or "").strip().lower()
        # Refresh heartbeat implicitly when the fused plugin polls
        with self._lock:
            rec = self._clients.get(app_key)
            if rec and rec.get("binding_id") == binding_id:
                now = self._now()
                rec["last_heartbeat_at"] = now
                rec["expires_at"] = now + self._heartbeat_ttl
        jobs, cancels = self._collect_poll_payload(app_key, binding_id)
        if jobs or cancels or wait_seconds <= 0:
            return {"jobs": jobs, "cancels": cancels}

        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        entry = (loop, ev)
        with self._lock:
            self._waiters.setdefault(app_key, set()).add(entry)
        try:
            # Re-check after registering waiter to prevent lost wakeup
            jobs, cancels = self._collect_poll_payload(app_key, binding_id)
            if jobs or cancels:
                return {"jobs": jobs, "cancels": cancels}
            try:
                await asyncio.wait_for(ev.wait(), timeout=min(max(float(wait_seconds), 0.1), 25.0))
            except asyncio.TimeoutError:
                pass
            jobs, cancels = self._collect_poll_payload(app_key, binding_id)
            return {"jobs": jobs, "cancels": cancels}
        finally:
            with self._lock:
                self._waiters.get(app_key, set()).discard(entry)

    def ack_job(
        self,
        *,
        client_app: str,
        binding_id: str,
        dispatch_id: str,
        external_session_id: str,
    ) -> dict[str, Any] | None:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["client_app"] != app_key:
                return None
            if job["target_binding_id"] and job["target_binding_id"] != binding_id:
                return None
            if job["state"] == "QUEUED":
                job["state"] = "ACKED"
                job["acked_at"] = now
            if external_session_id:
                job["external_session_id"] = str(external_session_id).strip()[:128]
            return deepcopy(job)

    def get_job(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            return deepcopy(job) if job is not None else None

    def mark_completed(
        self,
        *,
        client_app: str,
        binding_id: str,
        dispatch_id: str,
        external_session_id: str = "",
    ) -> tuple[bool, dict[str, Any] | None]:
        """Atomically transition a desktop job to COMPLETED. Returns (first_completion, job)."""
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["client_app"] != app_key:
                return False, None
            if job["target_binding_id"] and job["target_binding_id"] != binding_id:
                return False, None
            if external_session_id and not job.get("external_session_id"):
                job["external_session_id"] = str(external_session_id).strip()[:128]
            if job["state"] in ("COMPLETED", "CANCELLED"):
                return False, deepcopy(job)
            job["state"] = "COMPLETED"
            job["completed_at"] = now
            return True, deepcopy(job)

    def request_cancel(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["state"] in ("COMPLETED", "CANCELLED"):
                return None
            job["state"] = "CANCELLED"
            job["completed_at"] = self._now()
            app_key = job["client_app"]
            ext_sid = str(job.get("external_session_id") or "").strip()
            if ext_sid:
                self._pending_cancels.setdefault(app_key, []).append(
                    {"dispatch_id": dispatch_id, "session_id": ext_sid}
                )
            out = deepcopy(job)
        self._wake_waiters(app_key)
        return out
