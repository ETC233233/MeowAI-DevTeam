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
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable

from ..private_directory import protect_directory, verify_role_file
from ..quota_center import _observation_file_lock


# Do not persist prompts, titles, provider credentials, final answers or active
# session lists. Only retain what /complete and /cancel require. The launch
# release receipt is needed while ACK is unknown, and discarded as soon as ACK
# or terminal settlement makes it unusable.
_JOB_FIELDS = frozenset({
    "dispatch_id", "client_app", "target_binding_id", "task_id", "attempt_id",
    "mode", "repo_ref", "repo_path", "base_sha", "target_commit_sha",
    "worktree_path", "reservation_id", "claim_receipt", "state",
    "external_session_id", "acked_selected_provider", "acked_selected_model",
    "acked_selected_effort", "budget_settled", "created_at", "acked_at",
    "completed_at", "prev_state", "completion_key", "cancel_requested",
})
_CLIENT_FIELDS = frozenset({"client_app", "binding_id", "last_heartbeat_at", "expires_at"})
_TERMINAL = ("COMPLETED", "CANCELLED_SETTLED")


class _BrokerJournal:
    """Local single-owner journal; each transition commits before its HTTP response.

    Refuse a second broker over the same journal rather than rolling back another
    live process's in-flight completion. OS releases the lock on process death.
    """

    def __init__(self, state_dir: Path) -> None:
        protect_directory(state_dir)
        self.path = state_dir / "desktop.sqlite3"
        self._guard = _observation_file_lock(self.path, timeout_seconds=0)
        self._guard.__enter__()
        try:
            if os.path.lexists(self.path):
                verify_role_file(self.path)
            else:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
            with closing(self._connect()) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS hosts (id TEXT PRIMARY KEY, lease TEXT NOT NULL)")
        except BaseException:
            self.close()
            raise

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA secure_delete=ON")
        return conn

    def load(self) -> tuple[dict[str, dict], dict[str, dict]]:
        with closing(self._connect()) as conn:
            jobs = {key: json.loads(raw) for key, raw in conn.execute("SELECT id, receipt FROM jobs")}
            hosts = {key: json.loads(raw) for key, raw in conn.execute("SELECT id, lease FROM hosts")}
        return jobs, hosts

    def save_job(self, job: dict[str, Any]) -> None:
        record = {key: job[key] for key in _JOB_FIELDS if key in job}
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?)",
                         (job["dispatch_id"], json.dumps(record, ensure_ascii=False)))

    def save_host(self, rec: dict[str, Any]) -> None:
        record = {key: rec[key] for key in _CLIENT_FIELDS}
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO hosts VALUES (?, ?)",
                         (rec["client_app"], json.dumps(record, ensure_ascii=False)))

    def close(self) -> None:
        if self._guard is not None:
            guard, self._guard = self._guard, None
            guard.__exit__(None, None, None)


class DesktopFusionBroker:
    """Thread-safe + asyncio.Event broker connecting 8770 to native desktop client plugins."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        heartbeat_ttl_seconds: float = 45.0,
        state_dir: Path | None = None,
    ) -> None:
        self._clock = clock or time.time
        self._heartbeat_ttl = float(heartbeat_ttl_seconds)
        self._lock = threading.RLock()
        # client_app -> {binding_id, plugin_version, capabilities, active_sessions, last_heartbeat_at, expires_at, ...}
        self._clients: dict[str, dict[str, Any]] = {}
        # dispatch_id -> job dict
        self._jobs: dict[str, dict[str, Any]] = {}
        # (client_app, binding_id) -> set of (loop, asyncio.Event)
        self._waiters: dict[tuple[str, str], set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}

        self._journal = None if state_dir is None else _BrokerJournal(Path(state_dir))
        self._closed = False
        if self._journal is not None:
            try:
                self._restore()
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._journal is not None:
                self._journal.close()

    def _replace_job(self, job: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("desktop fusion broker is closed")
        if self._journal is not None:
            self._journal.save_job(job)
        self._jobs[job["dispatch_id"]] = job

    def _replace_client(self, rec: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("desktop fusion broker is closed")
        if self._journal is not None:
            self._journal.save_host(rec)
        self._clients[rec["client_app"]] = rec

    def _restore(self) -> None:
        jobs, hosts = self._journal.load()
        for app_key, rec in hosts.items():
            # Preserve binding lease exclusion, but a restored lease does NOT
            # prove a real live desktop host. Await a fresh heartbeat/poll.
            self._clients[app_key] = {**rec, "_restored": True, "plugin_version": "",
                                      "capabilities": [], "active_sessions": []}
        for dispatch_id, job in jobs.items():
            if job["dispatch_id"] != dispatch_id:
                raise ValueError("desktop fusion journal contains a mismatched dispatch")
            if job["state"] == "COMPLETING":
                # The prior process may have settled money or written its
                # report; repeat only the admissible frozen receipt and let
                # the idempotent downstream ledger/report reconcile it.
                job["state"] = "CANCELLED" if job.get("cancel_requested") else job["prev_state"]
            if job["state"] == "QUEUED":
                # A pre-crash poll may have reached the plugin. Never redeliver
                # instructions or admit a new ACK for an unconfirmed launch.
                job["state"] = "RECOVERING"
            if job["state"] not in ("RECOVERING", "ACKED", "CANCELLED", *_TERMINAL):
                raise ValueError("desktop fusion journal contains an unknown state")
            self._replace_job(job)

    def recovery_jobs(self) -> list[dict[str, Any]]:
        """Only locally restored pending attempts require startup reconciliation."""
        with self._lock:
            return deepcopy([j for j in self._jobs.values() if j["state"] not in _TERMINAL])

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
            self._replace_client(rec)
            return True, deepcopy(rec)

    def is_online(self, client_app: str) -> bool:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            rec = self._clients.get(app_key)
            return bool(rec and not rec.get("_restored") and float(rec.get("expires_at") or 0.0) > now)

    def active_client(self, client_app: str) -> dict[str, Any] | None:
        app_key = str(client_app or "").strip().lower()
        now = self._now()
        with self._lock:
            rec = self._clients.get(app_key)
            if not rec or rec.get("_restored") or float(rec.get("expires_at") or 0.0) <= now:
                return None
            return deepcopy(rec)

    def status_snapshot(self) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            clients_out: dict[str, Any] = {}
            for app_key, rec in sorted(self._clients.items()):
                online = not rec.get("_restored") and float(rec.get("expires_at") or 0.0) > now
                queued = sum(
                    1
                    for j in self._jobs.values()
                    if j["client_app"] == app_key and j["state"] in ("QUEUED", "ACKED", "COMPLETING", "RECOVERING", "CANCELLED")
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
            if client_rec is None or client_rec.get("_restored") or float(client_rec.get("expires_at") or 0.0) <= now:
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
            self._replace_job(job)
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
            if self._closed:
                raise RuntimeError("desktop fusion broker is closed")
            rec = self._clients.get(app_key)
            can_start = bool(rec and rec.get("binding_id") == binding_id and not rec.get("_restored")
                             and float(rec.get("expires_at") or 0) > self._now())
            jobs = [
                self._public_job_view(j)
                for j in self._jobs.values()
                if can_start and j["client_app"] == app_key
                and j["state"] == "QUEUED"
                and j["target_binding_id"] == binding_id
            ]
            # A poll response can be lost or the native cancel call can time
            # out.  Keep redelivering until a terminal completion is accepted.
            cancels = [
                {"dispatch_id": j["dispatch_id"], "session_id": j["external_session_id"]}
                for j in self._jobs.values()
                if j["client_app"] == app_key and j["target_binding_id"] == binding_id
                and j["state"] not in _TERMINAL and j.get("cancel_requested") and j["external_session_id"]
            ]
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
                self._replace_client({**rec, "last_heartbeat_at": now, "expires_at": now + self._heartbeat_ttl,
                                      "_restored": False})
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

    @staticmethod
    def _ack_tuple(external_session_id: str, selected_provider: str, selected_model: str,
                   selected_effort: str) -> tuple[str, str, str, str]:
        return (str(external_session_id or "").strip()[:128],
                str(selected_provider or "").strip()[:64], str(selected_model or "").strip()[:128],
                str(selected_effort or "").strip()[:32])

    def recover_ack(self, *, client_app: str, binding_id: str, dispatch_id: str,
                    external_session_id: str, selected_provider: str = "",
                    selected_model: str = "", selected_effort: str = "") -> tuple[str, dict | None]:
        """Read a durable, exact ACK after an uncertain transport response.

        This must never give a caller permission to issue a new native prompt,
        even if the original attempt is still active.
        """
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None or job["client_app"] != client_app or job["target_binding_id"] != binding_id:
                return "NOT_FOUND", None
            observed = self._ack_tuple(external_session_id, selected_provider, selected_model, selected_effort)
            original = self._ack_tuple(job.get("external_session_id", ""), job.get("acked_selected_provider", ""),
                                       job.get("acked_selected_model", ""), job.get("acked_selected_effort", ""))
            if job.get("acked_at") is None or observed != original:
                return "CONFLICT", deepcopy(job)
            return "IDEMPOTENT", deepcopy(job)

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
            if job["state"] in ("CANCELLED", "CANCELLED_SETTLED", "COMPLETED", "COMPLETING", "RECOVERING"):
                return "CONFLICT", deepcopy(job)
            if job["state"] == "ACKED":
                return self.recover_ack(
                    client_app=app_key, binding_id=clean_bid, dispatch_id=dispatch_id,
                    external_session_id=clean_sid, selected_provider=selected_provider,
                    selected_model=selected_model, selected_effort=selected_effort,
                )
            rec = self._clients.get(app_key)
            if (not rec or rec.get("binding_id") != clean_bid or rec.get("_restored")
                    or float(rec.get("expires_at") or 0) <= now):
                return "CONFLICT", deepcopy(job)
            job = dict(job)
            job["state"] = "ACKED"
            job["claim_receipt"] = ""
            job["acked_at"] = now
            job["external_session_id"] = clean_sid
            job["acked_selected_provider"] = str(selected_provider or "").strip()[:64]
            job["acked_selected_model"] = str(selected_model or "").strip()[:128]
            job["acked_selected_effort"] = str(selected_effort or "").strip()[:32]
            self._replace_job(job)
            return "OK", deepcopy(job)

    def may_launch(self, dispatch_id: str, *, client_app: str, binding_id: str) -> bool:
        """Check current host ownership and the ACK fence in one broker lock."""
        with self._lock:
            job = self._jobs.get(dispatch_id)
            rec = self._clients.get(client_app)
            return bool(job and job["state"] == "ACKED" and not job.get("cancel_requested")
                        and job["client_app"] == client_app and job["target_binding_id"] == binding_id
                        and rec and rec.get("binding_id") == binding_id and not rec.get("_restored")
                        and float(rec.get("expires_at") or 0) > self._now())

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
        completion_key: str = "",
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
            if job["acked_at"] is not None and job["external_session_id"] != clean_sid:
                return "SESSION_MISMATCH", deepcopy(job)
            if job.get("completion_key") and job["completion_key"] != completion_key:
                return "COMPLETION_CONFLICT", deepcopy(job)
            if job["state"] in ("COMPLETED", "CANCELLED_SETTLED"):
                return "ALREADY_COMPLETED", deepcopy(job)
            if job["state"] == "COMPLETING":
                return "IN_FLIGHT", deepcopy(job)
            prev_state = job["state"]
            job = dict(job)
            job["prev_state"] = prev_state
            job["state"] = "COMPLETING"
            self._replace_job(job)
            return ("PROCEED_CANCELLED" if prev_state == "CANCELLED" else "PROCEED"), deepcopy(job)

    def lock_completion_payload(self, dispatch_id: str, completion_key: str) -> None:
        """Freeze an admissible receipt before any financial or execution mutation."""
        with self._lock:
            job = self._jobs[dispatch_id]
            if job["state"] != "COMPLETING":
                raise RuntimeError("completion lock not held")
            if job.get("completion_key") and job["completion_key"] != completion_key:
                raise RuntimeError("completion payload conflict")
            self._replace_job({**job, "completion_key": completion_key})

    def cancel_requested(self, dispatch_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            return bool(job and (job.get("cancel_requested") or job["state"] == "CANCELLED"))

    def finish_complete(self, dispatch_id: str, *, settled: bool, budget_settled: bool = False, cancelled: bool = False) -> None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if job is None:
                return
            job = dict(job)
            if budget_settled:
                job["budget_settled"] = True
            if settled:
                job["state"] = "CANCELLED_SETTLED" if cancelled else "COMPLETED"
                job["completed_at"] = self._now()
                job["claim_receipt"] = ""
            else:
                # A cancel that raced with a pending settlement must survive.
                job["state"] = "CANCELLED" if job.get("cancel_requested") else str(job.get("prev_state") or "ACKED")
            self._replace_job(job)

    def request_cancel(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(dispatch_id)
            if (job is None or job.get("cancel_requested")
                    or job["state"] in ("COMPLETED", "CANCELLED", "CANCELLED_SETTLED")):
                return None
            job = dict(job)
            job["cancel_requested"] = True
            # Preserve exclusive completion ownership during an in-flight
            # cancellation.  finish_complete will restore CANCELLED on retry.
            if job["state"] != "COMPLETING":
                job["state"] = "CANCELLED"
            app_key = job["client_app"]
            target_bid = job["target_binding_id"]
            self._replace_job(job)
            out = deepcopy(job)
        self._wake_waiters(app_key, target_bid)
        return out
