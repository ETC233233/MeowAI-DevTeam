"""Zero-polling CLI waiter for MeowAI 1.1 instant Leader wakeup (P0-2).

Blocks on `GET /api/v1/engine/pipeline/await` (server-side asyncio.Event wait)
and exits 0 with a JSON summary the moment any (or all) watched tasks reach a
settled state (`QA_PASSED`, `PIPELINE_ESCALATED`, `COMPLETED_READONLY`, etc.).
Designed to run as a background command so Antigravity's Reactive Wakeup
immediately resumes the active Leader conversation without timers or polling.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

import httpx


def _resolve_token(token_file: str | None) -> str:
    if token_file:
        p = Path(token_file.strip())
        if not p.is_file():
            raise FileNotFoundError(f"Token file not found: {p}")
        tok = p.read_text(encoding="utf-8").strip()
        if not tok:
            raise ValueError(f"Token file is empty: {p}")
        return tok
    val = os.environ.get("MEOW_COCKPIT_TOKEN", "").strip()
    if val:
        return val
    raise ValueError("Missing auth token: pass --token-file or set MEOW_COCKPIT_TOKEN")


def wait_for_tasks(
    *,
    task_ids: list[str],
    token: str,
    port: int = 8770,
    timeout_s: float = 300.0,
    wait_all: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    clean_ids = [t.strip() for t in task_ids if isinstance(t, str) and t.strip()]
    if not clean_ids:
        raise ValueError("At least one --task-id is required")
    clamped = max(0.05, min(float(timeout_s), 600.0))
    origin = f"http://127.0.0.1:{int(port)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Origin": origin,
    }
    params = {
        "task_ids": ",".join(clean_ids),
        "timeout_s": str(clamped),
        "wait_all": "true" if wait_all else "false",
    }
    with httpx.Client(
        base_url=origin,
        headers=headers,
        timeout=clamped + 15.0,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
    ) as client:
        resp = client.get("/api/v1/engine/pipeline/await", params=params)
        if resp.status_code != 200:
            detail = resp.text[:300]
            raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
        return resp.json()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wait for MeowAI V1 pipeline task(s) to settle.")
    parser.add_argument("--task-id", action="append", required=True, dest="task_ids", help="Task ID to watch (repeatable)")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--timeout", type=float, default=300.0, help="Max wait seconds (0.05..600)")
    parser.add_argument("--wait-all", action="store_true", help="Wait until all specified tasks settle")
    parser.add_argument("--token-file", default=None, help="Path to local private MCP or Owner token file")
    args = parser.parse_args(argv)

    try:
        token = _resolve_token(args.token_file)
        result = wait_for_tasks(
            task_ids=args.task_ids,
            token=token,
            port=args.port,
            timeout_s=args.timeout,
            wait_all=args.wait_all,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 2 if result.get("timed_out") else 0


if __name__ == "__main__":
    raise SystemExit(main())
