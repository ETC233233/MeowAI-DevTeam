"""Open only a configured live loopback queue. Never starts a simulated worker."""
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
DEFAULT_BRIDGE_PORT = 8766
DEFAULT_BRIDGE_URL = f"http://127.0.0.1:{DEFAULT_BRIDGE_PORT}/"
DEFAULT_HUB_URL = f"http://127.0.0.1:{QUEUES['Unified']}/"
MAX_LOG_BYTES = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def default_neon_data_dir() -> Path:
    configured = os.environ.get("MEOW_HUB_NEON_DATA_DIR", "").strip()
    if configured:
        return Path(configured)
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    return base / "MeowAI-Workbench-Bridge" / "neon"


def default_log_dir() -> Path:
    configured = os.environ.get("MEOW_HUB_LOG_DIR", "").strip()
    if configured:
        return Path(configured)
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    return base / "MeowAI-Workbench-Bridge" / "logs"


def default_bridge_config_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config.plugin.json"


def _open_log_stream(log_path: Path, *, max_bytes: int = MAX_LOG_BYTES):
    _protect_user_dir(log_path.parent)
    if log_path.is_file() and log_path.stat().st_size >= max_bytes:
        rotated = log_path.with_suffix(log_path.suffix + ".1")
        log_path.replace(rotated)
    stream = log_path.open("ab")
    header = f"\n=== MeowAI launch {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n".encode("utf-8")
    stream.write(header)
    stream.flush()
    return stream


def _spawn_with_log(
    cmd: list[str],
    *,
    log_path: Path,
    env: dict[str, str] | None = None,
    spawner=None,
):
    spawn = spawner or subprocess.Popen
    log_stream = _open_log_stream(log_path)
    try:
        return spawn(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    finally:
        log_stream.close()


def is_bridge_ready(url: str = DEFAULT_BRIDGE_URL, neon_dir: Path | None = None) -> bool:
    """Return True only when 8766 health is a writable V1 bridge and neon roles.local.json exists."""
    target_dir = neon_dir or default_neon_data_dir()
    if not (target_dir / "roles.local.json").is_file():
        return False
    try:
        with build_opener(NoRedirect).open(url.rstrip("/") + "/health", timeout=1) as response:
            health = json.loads(response.read(4096))
        return (
            isinstance(health, dict)
            and health.get("mode") == "bridge"
            and health.get("status") == "ok"
            and health.get("protocol_version") == "1"
            and health.get("read_only") is not True
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def is_hub_ready(url: str = DEFAULT_HUB_URL) -> bool:
    """Return True when the 8770 unified hub responds with expected bridge mounts."""
    try:
        with build_opener(NoRedirect).open(url.rstrip("/") + "/api/hub/bridges", timeout=1) as response:
            info = json.loads(response.read(4096))
        return info.get("mode") == "unified_bridge" and {b["id"] for b in info["bridges"]} == {"neon", "deepseek"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def ensure_bridge_running(
    *,
    url: str = DEFAULT_BRIDGE_URL,
    port: int = DEFAULT_BRIDGE_PORT,
    neon_dir: Path | None = None,
    config_path: Path | None = None,
    log_dir: Path | None = None,
    env: dict[str, str] | None = None,
    probe_fn=None,
    spawner=None,
    sleep_fn=time.sleep,
    timeout_seconds: float = 8.0,
    poll_interval: float = 0.25,
) -> bool:
    """Ensure the real 8766 Neon bridge and roles.local.json are ready before starting 8770."""
    resolved_neon_dir = (neon_dir or default_neon_data_dir()).resolve()
    resolved_config = (config_path or default_bridge_config_path()).resolve()
    resolved_log_dir = (log_dir or default_log_dir()).resolve()
    log_path = resolved_log_dir / f"bridge-{port}.log"
    probe = probe_fn or (lambda: is_bridge_ready(url=url, neon_dir=resolved_neon_dir))
    if probe():
        return True
    if not resolved_config.is_file():
        print(f"Bridge config missing: {resolved_config}. Check startup log: {log_path}", file=sys.stderr)
        return False
    _protect_user_dir(resolved_neon_dir)
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "meowteam",
        "--port",
        str(port),
        "--config",
        str(resolved_config),
        "--data-dir",
        str(resolved_neon_dir),
    ]
    _spawn_with_log(cmd, log_path=log_path, env=env, spawner=spawner)
    polls = max(1, int(round(timeout_seconds / max(poll_interval, 0.05))))
    for _ in range(polls):
        sleep_fn(poll_interval)
        if probe():
            return True
    print(f"Real Neon bridge unavailable on {url}; check startup log: {log_path}", file=sys.stderr)
    return False


def ensure_hub_running(
    *,
    url: str = DEFAULT_HUB_URL,
    port: int = QUEUES["Unified"],
    neon_dir: Path | None = None,
    log_dir: Path | None = None,
    env: dict[str, str] | None = None,
    probe_fn=None,
    spawner=None,
    sleep_fn=time.sleep,
    timeout_seconds: float = 8.0,
    poll_interval: float = 0.25,
) -> bool:
    """Ensure the 8770 unified workbench hub is running, spawning it with log capture if needed."""
    resolved_neon_dir = (neon_dir or default_neon_data_dir()).resolve()
    resolved_log_dir = (log_dir or default_log_dir()).resolve()
    log_path = resolved_log_dir / f"hub-{port}.log"
    probe = probe_fn or (lambda: is_hub_ready(url=url))
    if probe():
        return True
    child_env = dict(os.environ if env is None else env)
    child_env.setdefault("MEOW_HUB_NEON_DATA_DIR", str(resolved_neon_dir))
    cmd = [sys.executable, "-B", "-m", "meowteam.unified"]
    _spawn_with_log(cmd, log_path=log_path, env=child_env, spawner=spawner)
    polls = max(1, int(round(timeout_seconds / max(poll_interval, 0.05))))
    for _ in range(polls):
        sleep_fn(poll_interval)
        if probe():
            return True
    print(f"Unified workbench unavailable; no simulator was started. Check startup log: {log_path}", file=sys.stderr)
    return False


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
        if not is_hub_ready(url=url):
            neon_dir = default_neon_data_dir()
            log_dir = default_log_dir()
            if not ensure_bridge_running(neon_dir=neon_dir, log_dir=log_dir):
                return 1
            if not ensure_hub_running(url=url, neon_dir=neon_dir, log_dir=log_dir):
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