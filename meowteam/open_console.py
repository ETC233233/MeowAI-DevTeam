"""Open only a configured live loopback queue. Never starts a worker."""
import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from tempfile import mkstemp
from urllib.request import HTTPRedirectHandler, build_opener

from .private_directory import protect_directory as _protect_user_dir
from .unified import default_bootstrap_dir

QUEUES = {"Unified": 8770, "Antigravity": 8766, "DeepSeek": 18765}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def issue_bootstrap(bootstrap_dir: Path | None = None, *, ttl_seconds: int = 60) -> str:
    target = bootstrap_dir or default_bootstrap_dir()
    _protect_user_dir(target)
    code = secrets.token_urlsafe(32)
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    handle, tmp_name = mkstemp(prefix=".otp-", suffix=".tmp", dir=target)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"expires_at": time.time() + ttl_seconds, "role": "leader"}, stream)
        tmp_path.replace(target / f"{code_hash}.json")
    finally:
        tmp_path.unlink(missing_ok=True)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", "-Team", choices=QUEUES, default="Unified")
    parser.add_argument("--no-browser", "-NoBrowser", action="store_true")
    args = parser.parse_args()
    url = "http://127.0.0.1:" + str(QUEUES[args.team]) + "/"
    if args.team == "Unified":
        def ready():
            try:
                with build_opener(NoRedirect).open(url + "api/hub/bridges", timeout=1) as response:
                    info = json.loads(response.read(4096))
                return info.get("mode") == "unified_bridge" and {b["id"] for b in info["bridges"]} == {"neon", "deepseek"}
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                return False

        if not ready():
            subprocess.Popen(
                [sys.executable, "-B", "-m", "meowteam.unified"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for _ in range(15):
                time.sleep(0.25)
                if ready():
                    break
            else:
                print("Unified workbench unavailable; no simulator was started.", file=sys.stderr)
                return 1
        if args.no_browser:
            return show(url, args)
        code = issue_bootstrap()
        return show(url, args, launch_url=f"{url}#bootstrap={code}")

    try:
        with build_opener(NoRedirect).open(url + "health", timeout=4) as response:
            health = json.loads(response.read(4096))
        if (
            not isinstance(health, dict)
            or health.get("mode") != "bridge"
            or health.get("status") != "ok"
            or health.get("protocol_version") != "1"
            or health.get("read_only") is True
        ):
            raise ValueError("not a real queue")
    except (OSError, ValueError):
        print(f"Real {args.team} queue unavailable: {url}. No simulated server started.", file=sys.stderr)
        return 1
    return show(url, args)


def show(url, args, *, launch_url=None):
    print(f"MeowAI real queue ({args.team}): {url}")
    if not args.no_browser and not webbrowser.open(launch_url or url):
        print(f"Open {url} in your browser.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())