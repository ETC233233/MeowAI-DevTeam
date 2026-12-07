"""CLI collector for the Gemini shared subscription pool (`collector:antigravity_usage`).

Reads the local Antigravity installation reference (`~/.gemini/antigravity/installation_id`),
signs verified 5-hour / weekly remaining percentage observations with HMAC-SHA256 using
`MEOWTEAM_COLLECTOR_SECRET`, and writes `quota-observations.json` without ever extending
an existing snapshot's TTL upon re-import.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from meowteam.v1.quota_collector import (
    read_local_antigravity_account_ref,
    write_signed_gemini_observations,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Write a signed Gemini shared-pool quota observation snapshot")
    p.add_argument("--out", required=True, help="Target quota-observations.json path")
    p.add_argument("--five-hour-pct", type=float, required=True, help="Remaining 5-hour quota percentage (0-100)")
    p.add_argument("--weekly-pct", type=float, required=True, help="Remaining weekly quota percentage (0-100)")
    p.add_argument("--ttl-seconds", type=float, default=600.0, help="Snapshot validity TTL in seconds (<= 900)")
    p.add_argument("--account-ref", default="", help="Override account_ref (defaults to local Antigravity installation_id)")
    p.add_argument("--cooldown-until", default="", help="Optional UTC ISO8601 cooldown_until timestamp")
    p.add_argument("--basis", default="antigravity_usage_panel", help="Observation basis description")
    p.add_argument("--secret-env", default="MEOWTEAM_COLLECTOR_SECRET", help="Environment variable holding HMAC secret")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw_secret = os.environ.get(args.secret_env, "").strip()
    if not raw_secret:
        print(f"ERROR: environment variable {args.secret_env} is required", file=sys.stderr)
        return 2
    account_ref = args.account_ref.strip() or read_local_antigravity_account_ref()
    if not account_ref:
        print("ERROR: unable to read local Antigravity installation_id; pass --account-ref explicitly", file=sys.stderr)
        return 2
    cd_dt = datetime.fromisoformat(args.cooldown_until.strip()).astimezone(timezone.utc) if args.cooldown_until.strip() else None
    row = write_signed_gemini_observations(
        Path(args.out),
        five_hour_pct=args.five_hour_pct,
        weekly_pct=args.weekly_pct,
        secret=raw_secret.encode("utf-8"),
        account_ref=account_ref,
        ttl_seconds=args.ttl_seconds,
        cooldown_until=cd_dt,
        observation_basis=args.basis,
    )
    safe_out = {k: v for k, v in row.items() if k != "signature"}
    safe_out["signed"] = True
    print(json.dumps(safe_out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
