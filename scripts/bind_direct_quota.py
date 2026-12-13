"""Owner-only local enrollment. Never replace an existing account automatically."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from meowteam.direct_quota import AG_POOLS, client_ref, read_native_quota, read_wallet
from meowteam.private_directory import verify_role_file


def enroll(state: Path, clients):
    config = state / "launcher.env.json"
    key = state / "collector_secret.local.txt"
    verify_role_file(key)
    verify_role_file(config)
    secret = key.read_bytes().strip()
    if not secret:
        raise ValueError("Missing local collector secret")
    original = config.read_bytes()
    settings = json.loads(original.decode("utf-8-sig"))
    pins = {}
    if "antigravity" in clients:
        account = client_ref("antigravity", read_native_quota(display_only=True), secret)
        pins.update(dict.fromkeys(AG_POOLS, account))
    if "harness" in clients:
        pins["deepseek"] = client_ref("harness", read_wallet(), secret)
    for pool, ref in pins.items():
        name = f"MEOW_QUOTA_{pool.upper()}_ACCOUNT_REF"
        if settings.setdefault(name, ref) != ref:
            raise ValueError(f"Existing binding differs for {pool}")
    fd, name = tempfile.mkstemp(dir=state)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(settings, output, indent=2, ensure_ascii=False)
        if config.read_bytes() != original:
            raise ValueError("Launcher configuration changed during enrollment")
        os.replace(name, config)
    finally:
        Path(name).unlink(missing_ok=True)
    print("Bound pools:", ", ".join(pins))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("clients", nargs="+", choices=["antigravity", "harness"])
    args = parser.parse_args()
    enroll(args.state_dir, args.clients)
