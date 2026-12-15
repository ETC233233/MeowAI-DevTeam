"""Native Desktop Client Fusion Broker for MeowAI 1.2+.

Security & convergence guarantees:
1. Per-binding host lock: a second MCP binding for the same client_app cannot hijack
   an active online desktop host while its heartbeat is unexpired (409).
2. Per-binding routing & cancellation: jobs and cancel notifications are keyed strictly
   by `(client_app, target_binding_id)` and delivered only to the owning binding.
3. Retryable completion state machine: jobs transition `QUEUED -> ACKED -> COMPLETING -> COMPLETED`
   (or `CANCELLED -> CANCELLED_SETTLED`), so mid-completion errors remain safely retryable
   and post-cancel stop/settlement callbacks are still accepted without allowing code/QA submission.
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
        # client_app -> {binding_id, plugin_version, capabilities, active_sessions, last_heartbeat_at, expires_at, ...}
        self._clients: dict[str, dict[str, Any]] = {}
        # dispatch_id -> job dict
        self._jobs: dict[str, dict[str, Any]] = {}
        # (client_app, binding_id) -> list of {dispatch_id, session_id}
        self._pending_cancels: dict[tuple[str, str], list[dict[str, str]]] = {}
        # (client_app, binding_id) -> set of (loop, asyncio.Event)
        self._waiters: dict[tuple[str, str], set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}

    def _now(self) -> float:
        return float(self._clock())

    def _wake_waiters(self, client_app: str, binding_id: str = "") -> None:
        with self._lock:
            waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
            for (app_k, bid_k), wset in self._waiters.items():
                if app_k == client_app and (not binding_id or bid_k == binding_id):
                    waiters.extend(wset)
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
    ) -> tuple[bool, dict[str, Any]]:
        """Record heartbeat. Returns `(False, active_owner)` if another binding holds an unexpired lease."""
        app_key = str(client_app or "").strip().lower()
        clean_bid = str(binding_id or "").strip()
        now = self._now()
        with self._lock:
            existing = self._clients.get(app_key)
            if (
                existing is not None
                and existing.get("binding_id") != clean_bid
                and float(existing.get("expires_at") or 0.0) > now
            ):
                return False, deepcopy(existing)
            rec = {
                "client_app": app_key,
                "binding_id": clean_bid,
                "plugin_version": str(plugin_version or "1.0").strip()[:64],
                "capabilities": [str(c).strip() for c in (capabilities or []) if str(c).strip()][:20],
                "active_sessions": [str(s).strip() for s in (active_sessions or []) if str(s).strip()][:20],
                "model_id": str(model_id or "").strip()[:64],
                "session_id": str(session_id or "").strip()[:128],
                "last_heartbeat_at": now,
                "expires_at": now + self._heartbeat_ttl,
            }
            self._clients[app_key] = rec
            return True, deepcopy(rec)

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
                    1
                    for j in self._jobs.values()
                    if j["client_app"] == app_key and j["state"] in ("QUEUED", "ACKED", "COMPLETING")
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
    ) -> dict[str, Any]:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            existing = self._jobs.get(dispatch_id)
            if existing is not None:
                return deepcopy(existing)
            client_rec = self._clients.get(app_key)
            if client_rec is None or float(client_rec.get("expires_at") or 0.0) <= now:
                raise RuntimeError(f"desktop fusion host offline for {app_key}")
            target_binding = str(client_rec["binding_id"])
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
                "state": "QUEUED",
                "external_session_id": "",
                "acked_selected_provider": "",
                "acked_selected_model": "",
                "acked_selected_effort": "",
                "budget_settled": False,
                "created_at": now,
                "acked_at": None,
                "completed_at": None,
            }
            self._jobs[dispatch_id] = job
            out = deepcopy(job)
        self._wake_waiters(app_key, target_binding)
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
        }

    def _collect_poll_payload(self, app_key: str, binding_id: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        with self._lock:
            jobs = [
                self._public_job_view(j)
                for j in self._jobs.values()
                if j["client_app"] == app_key
                and j["state"] == "QUEUED"
                and j["target_binding_id"] == binding_id
            ]
            cancels = list(self._pending_cancels.pop((app_key, binding_id), []))
        return jobs, cancels

    async def poll_jobs(
        self,
        *,
        client_app: str,
        binding_id: str,
        wait_seconds: float = 0.0,
    ) -> dict[str, Any]:
        app_key = str(client_app or "").strip().lower()
        clean_bid = str(binding_id or "").strip()
        with self._lock:
            rec = self._clients.get(app_key)
            if rec and rec.get("binding_id") == clean_bid:
                now = self._now()
                rec["last_heartbeat_at"] = now
                rec["expires_at"] = now + self._heartbeat_ttl
        jobs, cancels = self._collect_poll_payload(app_key, clean_bid)
        if jobs or cancels or wait_seconds <= 0:
            return {"jobs": jobs, "cancels": cancels}

        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        key = (app_key, clean_bid)
        entry = (loop, ev)
        with self._lock:
            self._waiters.setdefault(key, set()).add(entry)
        try:
            jobs, cancels = self._collect_poll_payload(app_key, clean_bid)
            if jobs or cancels:
                return {"jobs": jobs, "cancels": cancels}
            try:
                await asyncio.wait_for(ev.wait(), timeout=min(max(float(wait_seconds), 0.1), 25.0))
            except asyncio.TimeoutError:
                pass
            jobs, cancels = self._collect_poll_payload(app_key, clean_bid)
            return {"jobs": jobs, "cancels": cancels}
        finally:
            with self._lock:
                self._waiters.get(key, set()).discard(entry)

    def ack_job(
        self,
        *,
        client_app: str,
        binding_id: str,
        dispatch_id: str,
        external_session_id: str,
        selected_provider: str = "",
        selected_model: str = "",
        selected_effort: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically ACK a QUEUED job. Returns `(status, job)` where status in ('OK', 'IDEMPOTENT', 'NOT_FOUND', 'CONFLICT')."""
        app_key = str(client_app or "").strip().lower()
        clean_bid = str(binding_id or "").strip()
        clean_sid = str(external_session_id or "").strip()[:128]
        now = self._now()
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["client_app"] != app_key or job["target_binding_id"] != clean_bid:
                return "NOT_FOUND", None
            if job["state"] in ("CANCELLED", "CANCELLED_SETTLED", "COMPLETED", "COMPLETING"):
                return "CONFLICT", deepcopy(job)
            if job["state"] == "ACKED":
                if job["external_session_id"] == clean_sid:
                    return "IDEMPOTENT", deepcopy(job)
                return "CONFLICT", deepcopy(job)
            job["state"] = "ACKED"
            job["acked_at"] = now
            job["external_session_id"] = clean_sid
            job["acked_selected_provider"] = str(selected_provider or "").strip()[:64]
            job["acked_selected_model"] = str(selected_model or "").strip()[:128]
            job["acked_selected_effort"] = str(selected_effort or "").strip()[:32]
            return "OK", deepcopy(job)

    def get_job(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            return deepcopy(job) if job is not None else None

    def begin_complete(
        self,
        *,
        client_app: str,
        binding_id: str,
        dispatch_id: str,
        external_session_id: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """Acquire exclusive completion lock for a job.

        Returns `(status, job)`:
          - `'PROCEED'`: caller owns completion processing (`state` -> `'COMPLETING'`)
          - `'PROCEED_CANCELLED'`: job was cancelled; caller should record stop/budget settlement ONLY
          - `'ALREADY_COMPLETED'`: already finalized
          - `'IN_FLIGHT'`: another completion request is currently running
          - `'NOT_FOUND'`: unknown dispatch_id or binding mismatch
          - `'SESSION_MISMATCH'`: external_session_id does not match ACKed session
        """
        app_key = str(client_app or "").strip().lower()
        clean_bid = str(binding_id or "").strip()
        clean_sid = str(external_session_id or "").strip()[:128]
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["client_app"] != app_key or job["target_binding_id"] != clean_bid:
                return "NOT_FOUND", None
            if job["state"] in ("COMPLETED", "CANCELLED_SETTLED"):
                return "ALREADY_COMPLETED", deepcopy(job)
            if job["state"] == "COMPLETING":
                return "IN_FLIGHT", deepcopy(job)
            if job["acked_at"] is not None and job["external_session_id"] and clean_sid and clean_sid != job["external_session_id"]:
                return "SESSION_MISMATCH", deepcopy(job)
            prev_state = job["state"]
            job["prev_state"] = prev_state
            job["state"] = "COMPLETING"
            return ("PROCEED_CANCELLED" if prev_state == "CANCELLED" else "PROCEED"), deepcopy(job)

    def finish_complete(self, dispatch_id: str, *, settled: bool, budget_settled: bool = False, cancelled: bool = False) -> None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None:
                return
            if budget_settled:
                job["budget_settled"] = True
            if settled:
                job["state"] = "CANCELLED_SETTLED" if cancelled else "COMPLETED"
                job["completed_at"] = self._now()
            else:
                # Roll back to prior state so caller can safely retry after transient failure
                job["state"] = str(job.get("prev_state") or "ACKED")

    def request_cancel(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["state"] in ("COMPLETED", "CANCELLED", "CANCELLED_SETTLED"):
                return None
            job["state"] = "CANCELLED"
            app_key = job["client_app"]
            target_bid = job["target_binding_id"]
            ext_sid = str(job.get("external_session_id") or "").strip()
            if ext_sid and target_bid:
                self._pending_cancels.setdefault((app_key, target_bid), []).append(
                    {"dispatch_id": dispatch_id, "session_id": ext_sid}
                )
            out = deepcopy(job)
        self._wake_waiters(app_key, target_bid)
        return out
