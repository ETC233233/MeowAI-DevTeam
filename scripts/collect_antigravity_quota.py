"""One-shot native Antigravity quota refresh using Owner-pinned account and group IDs."""
import argparse
import json
import os
from pathlib import Path
import re

from meowteam.private_directory import verify_role_file
from meowteam.v1.antigravity_quota import (
    POOLS, AntigravityQuotaUnavailable, _provider_account_ref, collect_antigravity_observations, read_native_quota,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--observations", type=Path)
    action.add_argument("--probe", action="store_true", help="Inspect native capability without writing observations")
    action.add_argument("--identify", action="store_true", help="Print only opaque account reference and native group IDs")
    parser.add_argument("--secret-file", type=Path)
    args = parser.parse_args()
    if args.probe:
        try:
            response = read_native_quota()
        except AntigravityQuotaUnavailable as exc:
            print(json.dumps({"status": "unknown", "reason": str(exc)}))
            return 1
        groups = response.get("groups")
        print(json.dumps({"provider_account_present": bool(response.get("accountId")),
                          "native_groups": len(groups) if isinstance(groups, list) else 0}))
        return 0 if response.get("accountId") and groups else 1
    if args.secret_file is None:
        parser.error("--secret-file is required for identification or writing observations")
    key_path = args.secret_file.absolute()
    verify_role_file(key_path)
    secret = key_path.read_bytes().strip()
    if not secret:
        parser.error("collector signing secret is empty")
    if args.identify:
        try:
            response = read_native_quota()
            account = _provider_account_ref(response, secret)
        except AntigravityQuotaUnavailable as exc:
            print(json.dumps({"status": "unknown", "reason": str(exc)}))
            return 1
        groups = response.get("groups")
        ids = [group["id"] for group in groups or [] if isinstance(group, dict)
               and isinstance(group.get("id"), str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", group["id"])]
        if not ids or len(set(ids)) != len(ids):
            print(json.dumps({"status": "unknown", "reason": "native_group_ids_missing_or_ambiguous"}))
            return 1
        print(json.dumps({"account_ref": account, "native_group_ids": ids}))
        return 0
    accounts = {pool: os.getenv(f"MEOW_QUOTA_{pool.upper()}_ACCOUNT_REF", "").strip() for pool in POOLS}
    groups = {pool: os.getenv(f"MEOW_QUOTA_{pool.upper()}_GROUP_ID", "").strip() for pool in POOLS}
    status = collect_antigravity_observations(args.observations, secret=secret,
                                              expected_accounts=accounts, group_ids=groups)
    print(json.dumps(status))
    return int(any(status[pool] != "snapshot" for pool in POOLS))


if __name__ == "__main__":
    raise SystemExit(main())
