"""Read Codex subscriptions through the local App Server.

Protocol reference (MIT): T7moris/GPT-Niang, gpt-niang-usage/runtime/usage.mjs
at 6d7dd765ba4703ad5332e252f6420bdf1e88b3be. Implemented independently.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
from threading import Thread
import time

from ..quota_center import update_signed_pool_observation

POOL = "work_codex"
SOURCE = "collector:openai_usage"
WINDOWS = {300: "five_hour", 10080: "weekly"}


def _account_ref(result: dict, secret: bytes) -> str:
    account = result.get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise ValueError("no logged-in ChatGPT account in Codex")
    email = account.get("email")
    if not isinstance(email, str) or not email.strip():
        raise ValueError("Codex did not expose a stable account identifier")
    value = ("codex-app-server:chatgpt:" + email.strip().casefold()).encode("utf-8")
    return "codex:" + hmac.new(secret, value, hashlib.sha256).hexdigest()


def read_codex_quota(secret: bytes, *, executable: str | None = None, timeout: float = 20, display_only=False) -> dict:
    """Use only initialize and account reads. Vendor credentials stay inside Codex."""
    cli = executable or shutil.which("codex")
    if not cli:
        from .codex_adapter import find_bundled_codex_exe

        bundled = find_bundled_codex_exe()
        cli = str(bundled) if bundled is not None else None
    if not cli:
        raise ValueError("Codex App Server is unavailable")
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        [cli, "app-server", "--stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={key: value for key, value in os.environ.items()
             if not key.upper().startswith(("MEOW_", "MEOWTEAM_")) and key.upper() != "DEEPSEEK_API_KEY"},
    )
    replies = Queue()

    def pump() -> None:
        try:
            for line in proc.stdout:
                replies.put(line)
        finally:
            replies.put(None)

    reader = Thread(target=pump, daemon=True)
    reader.start()

    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def request(rpc_id: int, method: str, params: dict) -> dict:
        send({"id": rpc_id, "method": method, "params": params})
        while True:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Empty
                line = replies.get(timeout=remaining)
            except Empty:
                raise TimeoutError("Codex read-only request timed out") from None
            if line is None:
                raise ValueError("Codex App Server closed the read-only connection")
            try:
                response = json.loads(line)
            except ValueError:
                raise ValueError("invalid Codex App Server response") from None
            if not isinstance(response, dict) or response.get("id") != rpc_id:
                continue
            if "error" in response or not isinstance(response.get("result"), dict):
                raise ValueError(f"Codex read-only request failed: {method}")
            return response["result"]

    try:
        request(1, "initialize", {"clientInfo": {"name": "meowai-quota", "version": "1.0.0"}})
        send({"method": "initialized"})
        first_account = request(2, "account/read", {"refreshToken": False})
        first = _account_ref(first_account, secret)
        plan = first_account["account"].get("planType")
        if not display_only and plan != "plus":
            raise ValueError("this quota pool is configured for ChatGPT Plus")
        limits = request(3, "account/rateLimits/read", {})
        second_account = request(4, "account/read", {"refreshToken": False})
        second = _account_ref(second_account, secret)
        if second_account["account"].get("planType") != plan:
            raise ValueError("Codex subscription changed during quota collection")
        if not hmac.compare_digest(first, second):
            raise ValueError("Codex account changed during quota collection")
        if display_only:
            by_id = limits.get("rateLimitsByLimitId")
            rate = by_id.get("codex") if isinstance(by_id, dict) else limits.get("rateLimits")
            if not isinstance(rate, dict) or rate.get("limitId") != "codex":
                raise ValueError("missing Codex bucket")
            return {"account_ref": first, "account_plan": plan, "plan": rate.get("planType") or plan,
                    "windows": [rate.get("primary"), rate.get("secondary")]}
        return normalize_codex_windows(limits, first, datetime.now(timezone.utc))
    finally:
        proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        reader.join(timeout=2)
        proc.stdout.close()


def normalize_codex_windows(limits: dict, account_ref: str, now: datetime) -> dict:
    by_id = limits.get("rateLimitsByLimitId")
    rate = by_id.get("codex") if isinstance(by_id, dict) else limits.get("rateLimits")
    if not isinstance(rate, dict) or rate.get("limitId") != "codex":
        raise ValueError("missing exact Codex limit bucket")
    row = {
        "source": SOURCE, "pool_id": POOL, "provider": "openai_plus", "client_app": "chatgpt",
        "account_ref": account_ref, "identity_basis": "codex_app_server",
        "checked_at": now.isoformat(), "ttl_seconds": 120,
    }
    seen = set()
    expiry = now + timedelta(seconds=120)
    for w in (rate.get("primary"), rate.get("secondary")):
        if not isinstance(w, dict):
            continue
        duration = w.get("windowDurationMins")
        if type(duration) is not int or duration not in WINDOWS:
            continue
        field = WINDOWS[duration]
        used, reset = w.get("usedPercent"), w.get("resetsAt")
        if field in seen or type(used) not in (int, float) or not 0 <= used <= 100:
            raise ValueError("invalid Codex usage window")
        if type(reset) not in (int, float) or not math.isfinite(reset) or reset <= now.timestamp():
            raise ValueError("missing or expired Codex reset time")
        reset_at = datetime.fromtimestamp(reset, timezone.utc)
        row[field + "_pct"] = 100 - used
        row[field + "_reset_at"] = reset_at.isoformat()
        seen.add(field)
        expiry = min(expiry, reset_at)
    if len(seen) != len(WINDOWS):
        raise ValueError("Codex did not return both required quota windows")
    row["expires_at"] = expiry.isoformat()
    return row


def collect_codex_observation(path: Path, *, secret: bytes, expected_account_ref: str) -> dict:
    try:
        row = read_codex_quota(secret)
        if not expected_account_ref or not hmac.compare_digest(row["account_ref"], expected_account_ref):
            raise ValueError("Codex account does not match the configured binding")
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        row = {"source": SOURCE, "pool_id": POOL, "checked_at": datetime.now(timezone.utc).isoformat(),
               "error": "codex_quota_unavailable"}
    return update_signed_pool_observation(path, POOL, row, secret)
