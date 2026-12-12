"""One-shot Codex collector. Only a signed quota snapshot is written."""
import argparse
import os
from pathlib import Path

from meowteam.private_directory import verify_role_file
from meowteam.v1.codex_quota import collect_codex_observation, read_codex_quota


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--observations", type=Path)
    action.add_argument("--identify", action="store_true", help="Show only the opaque local account reference")
    parser.add_argument("--secret-file", type=Path, required=True)
    args = parser.parse_args()
    secret_path = args.secret_file.absolute()
    verify_role_file(secret_path)
    secret = secret_path.read_bytes().strip()
    if not secret:
        parser.error("collector signing secret is empty")
    if args.identify:
        try:
            row = read_codex_quota(secret)
        except (OSError, ValueError, OverflowError):
            parser.exit(1, "Codex account could not be verified.\n")
        print(row["account_ref"])
        return 0
    account = os.environ.get("MEOW_QUOTA_WORK_CODEX_ACCOUNT_REF", "")
    if not account:
        parser.error("MEOW_QUOTA_WORK_CODEX_ACCOUNT_REF is required")
    row = collect_codex_observation(args.observations, secret=secret, expected_account_ref=account)
    return int("error" in row)


if __name__ == "__main__":
    raise SystemExit(main())
