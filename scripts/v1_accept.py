"""MeowAI V1 live acceptance runner (`bridge` for S1-02, `e2e` for S1-05).

Fail-closed guarantees:
- Never starts a simulated/mock server and never fabricates client reports.
- Returns non-zero exit code if the live endpoint is offline, in mock/read-only mode,
  fails to achieve L2+ session binding, or fails to produce verifiable report evidence.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=req_headers, method=method)
    opener = build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(262_144).decode("utf-8", errors="replace")
            return int(resp.status), (json.loads(raw) if raw.strip() else {})
    except HTTPError as exc:
        raw = exc.read(262_144).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {"detail": str(exc)}
        except json.JSONDecodeError:
            parsed = {"detail": raw or str(exc)}
        return int(exc.code), parsed
    except (URLError, OSError, TimeoutError) as exc:
        return 0, {"detail": f"connection failed: {exc}"}


def run_bridge_acceptance(args: argparse.Namespace) -> int:
    base = args.url.rstrip("/")
    token = args.token or os.environ.get("MEOW_BRIDGE_LEADER_TOKEN", "").strip()
    conv_id = args.conversation_id or os.environ.get("MEOW_NEON_CONVERSATION_ID", "").strip()

    evidence: dict[str, Any] = {"mode": "bridge", "url": base, "checks": {}}

    # 1. Verify live writable bridge health (never accept mock or read-only)
    st, health = _http_json(f"{base}/health", timeout=5.0)
    evidence["checks"]["health"] = {"status": st, "body": health}
    if st != 200 or health.get("mode") != "bridge" or health.get("status") != "ok" or health.get("read_only") is True:
        evidence["result"] = "FAILED:LIVE_BRIDGE_UNAVAILABLE"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 1

    if not token:
        evidence["result"] = "FAILED:MISSING_LEADER_TOKEN"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 2

    if not conv_id:
        evidence["result"] = "FAILED:MISSING_CONVERSATION_ID"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 2

    auth_headers = {"Authorization": f"Bearer {token}", "Origin": base}

    # 2. Bind real Antigravity Neon session and require L2+ trust
    st_bind, bind_body = _http_json(
        f"{base}/api/v1/bridge/sessions/bind",
        method="POST",
        headers=auth_headers,
        body={
            "conversation_id": conv_id,
            "requested_model": "gemini-neon",
            "requested_effort": "high",
        },
        timeout=20.0,
    )
    redacted_bind = {k: v for k, v in bind_body.items() if k != "session_token"}
    evidence["checks"]["session_bind"] = {"status": st_bind, "body": redacted_bind}
    if st_bind != 201 or bind_body.get("trust_level") not in ("L2", "L3"):
        evidence["result"] = "FAILED:SESSION_BIND_BELOW_L2"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 3

    # 3. Require explicit task/attempt/dispatch binding for real dispatch & report check
    task_id = args.task_id or os.environ.get("MEOW_ACCEPT_TASK_ID", "").strip()
    attempt_id = args.attempt_id or os.environ.get("MEOW_ACCEPT_ATTEMPT_ID", "").strip()
    dispatch_id = args.dispatch_id or f"s1-02-accept-{uuid4().hex[:12]}"
    if not task_id or not attempt_id:
        evidence["result"] = "FAILED:MISSING_ENGINE_TASK_OR_ATTEMPT_FOR_DISPATCH"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 4

    dispatch_payload = {
        "task_id": task_id,
        "attempt_id": attempt_id,
        "dispatch_id": dispatch_id,
        "objective": "S1-02 real Neon bridge acceptance probe",
        "workspace_ref": args.workspace_ref or "",
        "base_sha": args.base_sha or "",
        "model": "gemini-neon",
        "effort": "high",
        "session_id": bind_body["session_id"],
        "session_token": bind_body["session_token"],
        "report_url": f"{base}/api/v1/bridge/report",
    }
    st_disp, disp_body = _http_json(
        f"{base}/api/v1/bridge/dispatch",
        method="POST",
        headers=auth_headers,
        body=dispatch_payload,
        timeout=30.0,
    )
    evidence["checks"]["dispatch"] = {"status": st_disp, "body": disp_body}
    if st_disp not in (200, 201) or disp_body.get("status") not in ("ACCEPTED", "ALREADY_ACCEPTED"):
        evidence["result"] = "FAILED:DISPATCH_REJECTED"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 5

    # Verify idempotent replay returns ALREADY_ACCEPTED
    st_dup, dup_body = _http_json(
        f"{base}/api/v1/bridge/dispatch",
        method="POST",
        headers=auth_headers,
        body=dispatch_payload,
        timeout=10.0,
    )
    evidence["checks"]["dispatch_idempotency"] = {"status": st_dup, "body": dup_body}
    if st_dup != 200 or dup_body.get("status") != "ALREADY_ACCEPTED":
        evidence["result"] = "FAILED:DISPATCH_IDEMPOTENCY_FAILED"
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        return 6

    # 4. Poll status by original dispatch_id waiting for real client report evidence
    deadline = time.monotonic() + float(args.timeout)
    last_status: dict[str, Any] = {}
    qs = urlencode({"dispatch_id": dispatch_id, "task_id": task_id, "attempt_id": attempt_id})
    while time.monotonic() < deadline:
        st_q, q_body = _http_json(f"{base}/api/v1/bridge/status?{qs}", headers=auth_headers, timeout=5.0)
        last_status = {"status": st_q, "body": q_body}
        if st_q == 200 and q_body.get("last_report_id"):
            evidence["checks"]["status_and_report"] = last_status
            evidence["result"] = "PASSED"
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
            return 0
        time.sleep(1.0)

    evidence["checks"]["status_and_report"] = last_status
    evidence["result"] = "FAILED:NO_REAL_CLIENT_REPORT_WITHIN_TIMEOUT"
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 7


def run_e2e_acceptance(args: argparse.Namespace) -> int:
    print(
        json.dumps(
            {
                "mode": "e2e",
                "url": args.url,
                "task_id": args.task_id,
                "result": "NOT_IMPLEMENTED_UNTIL_S1_05",
            },
            ensure_ascii=False,
        )
    )
    return 2


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MeowAI V1 live acceptance verification CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bridge = sub.add_parser("bridge", help="Verify S1-02 live 8766 Antigravity Neon bridge (L2+)")
    p_bridge.add_argument("--url", default="http://127.0.0.1:8766")
    p_bridge.add_argument("--token", default="")
    p_bridge.add_argument("--conversation-id", default="")
    p_bridge.add_argument("--task-id", default="")
    p_bridge.add_argument("--attempt-id", default="")
    p_bridge.add_argument("--dispatch-id", default="")
    p_bridge.add_argument("--workspace-ref", default="")
    p_bridge.add_argument("--base-sha", default="")
    p_bridge.add_argument("--timeout", type=float, default=30.0)

    p_e2e = sub.add_parser("e2e", help="Verify S1-05 end-to-end 8770 MeowLauncher acceptance")
    p_e2e.add_argument("--url", default="http://127.0.0.1:8770")
    p_e2e.add_argument("--task-id", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "bridge":
        return run_bridge_acceptance(args)
    return run_e2e_acceptance(args)


if __name__ == "__main__":
    raise SystemExit(main())
