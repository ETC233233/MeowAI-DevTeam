"""CLI collector for the DeepSeek wallet pool (`collector:deepseek_wallet`).

Fetches the official balance from `GET https://api.deepseek.com/user/balance`
using `DEEPSEEK_API_KEY`, signs the observation with HMAC-SHA256 using
`MEOWTEAM_COLLECTOR_SECRET` (or `--secret-file`), and atomically updates
the `deepseek` pool entry in `quota-observations.json`.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from meowteam.quota_center import MAX_AGE_SECONDS
from meowteam.v1.quota_collector import (
    DEEPSEEK_API_KEY_ENV,
    DEEPSEEK_BALANCE_URL,
    collect_and_write_deepseek_observation,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Collect signed DeepSeek official GET /user/balance quota observations"
    )
    p.add_argument("--observations", type=Path, required=True, help="Target quota-observations.json path")
    p.add_argument("--account-ref", default="deepseek:wallet", help="DeepSeek wallet account_ref")
    p.add_argument(
        "--currency",
        default="CNY",
        choices=("CNY",),
        help="Target balance currency (V1 gate enforces CNY-only isolation without USD conversion)",
    )
    p.add_argument("--ttl", type=float, default=120.0, help=f"Snapshot validity TTL in seconds (<= {MAX_AGE_SECONDS})")
    p.add_argument("--interval", type=float, default=60.0, help="Refresh interval in seconds when looping")
    p.add_argument("--timeout", type=float, default=10.0, help="HTTP request timeout in seconds")
    p.add_argument("--api-url", default=DEEPSEEK_BALANCE_URL, help="DeepSeek balance endpoint URL")
    p.add_argument("--secret-env", default="MEOWTEAM_COLLECTOR_SECRET", help="Env var holding HMAC secret")
    p.add_argument("--secret-file", type=Path, default=None, help="Optional file containing HMAC secret")
    p.add_argument("--once", action="store_true", help="Run a single collection cycle and exit")
    return p.parse_args(argv)


def _load_secret(args: argparse.Namespace) -> bytes | None:
    if args.secret_file is not None:
        try:
            raw = args.secret_file.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return raw.encode("utf-8") if raw else None
    raw = os.environ.get(args.secret_env, "").strip()
    return raw.encode("utf-8") if raw else None


def _summarize_result(result: dict) -> dict:
    row = result.get("row") or {}
    return {
        "ok": bool(result.get("ok")),
        "persisted": bool(result.get("persisted")),
        "is_available": result.get("is_available"),
        "target_currency": result.get("target_currency"),
        "target_total": result.get("target_total"),
        "error": result.get("error"),
        "checked_at": row.get("checked_at"),
        "expires_at": row.get("expires_at"),
        "signed": "signature" in row,
    }


def main(argv: list[str] | None = None, *, stop_event: threading.Event | None = None) -> int:
    args = parse_args(argv)
    api_key = os.environ.get(DEEPSEEK_API_KEY_ENV, "")
    if not api_key or not api_key.strip() or not api_key.isascii():
        print(f"ERROR: {DEEPSEEK_API_KEY_ENV} is missing or invalid (fail-closed).", file=sys.stderr)
        return 2

    secret = _load_secret(args)
    if secret is None:
        print("ERROR: collector HMAC secret is missing or unreadable (fail-closed).", file=sys.stderr)
        return 2

    if not (0 < args.ttl <= MAX_AGE_SECONDS):
        print(f"ERROR: --ttl must be within (0, {MAX_AGE_SECONDS}]", file=sys.stderr)
        return 2
    if not args.once and not (0 < args.interval < args.ttl):
        print("ERROR: --interval must be > 0 and < --ttl when looping", file=sys.stderr)
        return 2

    if args.once:
        res = collect_and_write_deepseek_observation(
            args.observations,
            api_key=api_key,
            secret=secret,
            account_ref=args.account_ref,
            target_currency=args.currency,
            ttl_seconds=args.ttl,
            timeout_seconds=args.timeout,
            api_url=args.api_url,
        )
        print(json.dumps(_summarize_result(res), ensure_ascii=False))
        return 0 if res.get("ok") else 1

    stop = stop_event or threading.Event()
    while not stop.is_set():
        res = collect_and_write_deepseek_observation(
            args.observations,
            api_key=api_key,
            secret=secret,
            account_ref=args.account_ref,
            target_currency=args.currency,
            ttl_seconds=args.ttl,
            timeout_seconds=args.timeout,
            api_url=args.api_url,
        )
        print(json.dumps(_summarize_result(res), ensure_ascii=False), flush=True)
        stop.wait(args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
