"""Desktop launcher. A fresh install can register tasks without a live bridge."""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser

import httpx
import uvicorn

from .private_directory import protect_directory
from .unified import _load_owner_token, configured_hub, default_state_dir

HOST = "127.0.0.1"
MARKER = "workbench-instance.local.json"


class LaunchError(Exception):
    """A message safe to display without credentials or configuration contents."""


def _write_new(path: Path, content: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(content)


def _configure(state: Path) -> None:
    config = state / "launcher.env.json"
    if config.exists():
        try:
            values = json.loads(config.read_text(encoding="utf-8-sig"))
        except ValueError:
            raise LaunchError("launcher.env.json 格式无效，请检查本机配置。") from None
        if not isinstance(values, dict) or not all(
            k.startswith(("MEOW_", "MEOWTEAM_")) and isinstance(v, (str, int, float, bool))
            for k, v in values.items()
        ):
            raise LaunchError("launcher.env.json 仅接受 MEOW_ 或 MEOWTEAM_ 开头的简单配置项。")
        os.environ.update({k: str(v) for k, v in values.items()})
    for name in ("neon", "deepseek"):
        os.environ.setdefault(f"MEOW_HUB_{name.upper()}_DATA_DIR", str(state / f"bridge-{name}"))


def _last_instance(state: Path) -> dict:
    path = state / MARKER
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if (isinstance(value, dict) and value.get("mode") in ("local", "connected")
                and isinstance(value.get("port"), int) and 1024 <= value["port"] <= 65535
                and isinstance(value.get("instance"), str) and len(value["instance"]) == 32):
            return value
    except ValueError:
        pass
    raise LaunchError("启动记录损坏，请先核对数据目录和运行中的工作台。")


def _mode(requested: str, previous: dict) -> str:
    if requested != "auto":
        return requested
    # Never silently downgrade a previously connected installation, or upgrade
    # a registration-only one merely because a role file appeared on disk.
    if previous:
        return previous["mode"]
    roles = Path(os.environ["MEOW_HUB_NEON_DATA_DIR"]) / "roles.local.json"
    return "connected" if roles.exists() else "local"


def _record_instance(state: Path, marker: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=state, mode="w", delete=False, encoding="utf-8") as out:
        json.dump(marker, out)
    os.replace(out.name, state / MARKER)


def _reuse(port: int, previous: dict, mode: str) -> bool:
    if not previous or previous.get("port") != port:
        return False
    try:
        res = httpx.get(f"http://{HOST}:{port}/health", trust_env=False, follow_redirects=False, timeout=2)
    except httpx.HTTPError:
        return False
    if res.status_code != 200 or res.headers.get("X-MeowAI-Instance") != previous["instance"]:
        return False
    if previous["mode"] != mode:
        raise LaunchError("该工作台正以其他模式运行。请先正常停止原实例，再切换模式。")
    return True


def _open_browser(state: Path, port: int) -> None:
    """Never print the one-time URL or put the code in a server access log."""
    try:
        directory = state / "bootstrap"
        protect_directory(directory)
        code = secrets.token_urlsafe(32)
        digest = hashlib.sha256(code.encode()).hexdigest()
        record = directory / f"{digest}.json"
        _write_new(record, json.dumps({"role": "leader", "expires_at": time.time() + 60}))
        url = f"http://{HOST}:{port}/#bootstrap={code}"
        if os.name == "nt":
            os.startfile(url)
        elif not webbrowser.open(url):
            record.unlink(missing_ok=True)
            raise LaunchError("no desktop")
    except (LaunchError, OSError, ValueError, webbrowser.Error, subprocess.SubprocessError):
        print("无法自动打开浏览器，请使用上面的本机地址登录。", file=sys.stderr)


def _ready(state: Path, marker: dict, browser: bool) -> None:
    mode = "本地登记，未开启派发" if marker["mode"] == "local" else "已加载桥接配置，派发须另行检查"
    print(f"MeowAI · {mode} · http://{HOST}:{marker['port']}/", flush=True)
    if browser:
        threading.Thread(target=_open_browser, args=(state, marker["port"]), daemon=True).start()


def launch(state: Path, port: int, requested: str, browser: bool) -> None:
    protect_directory(state)
    _configure(state)
    previous = _last_instance(state)
    mode = _mode(requested, previous)
    # Reserve the listener before touching credentials, migrating the database
    # or starting recovery. A different service returning {"ok":true} is not ours.
    with socket.socket() as listener:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((HOST, port))
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            if not _reuse(port, previous, mode):
                raise LaunchError(f"端口 {port} 已占用或不可用，未确认是本目录的工作台。") from None
            _ready(state, previous, browser)
            return
        if previous and previous.get("port") != port and _reuse(previous["port"], previous, mode):
            raise LaunchError("该数据目录已有运行中的工作台，请使用原端口。")
        db = os.environ.get("MEOW_V1_DB_PATH", "").strip()
        if db and (not Path(db).is_absolute() or not Path(db).is_file()):
            raise LaunchError("MEOW_V1_DB_PATH 必须指向已有数据库的绝对路径，请核对目录。")
        if mode == "connected" and not (Path(os.environ["MEOW_HUB_NEON_DATA_DIR"]) / "roles.local.json").is_file():
            raise LaunchError("缺少 Neon 桥的 roles.local.json。请核对配置，或显式选择本地登记模式。")
        owner_file = state / "owner_token.local.txt"
        if not owner_file.exists():
            _write_new(owner_file, secrets.token_urlsafe(36) + "\n")
        owner = _load_owner_token(owner_file)
        if not owner:
            raise LaunchError("Owner 文件或上级目录权限不合要求。请使用本机私有目录。")
        app = configured_hub(
            port=port, state_dir=state, bootstrap_dir=state / "bootstrap",
            v1_db=Path(db) if db else None, owner_token=owner, local_only=mode == "local",
        )
        marker = {"instance": secrets.token_hex(16), "mode": mode, "port": port}
        app.state.launcher_instance = marker["instance"]

        class DesktopServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started:
                    _record_instance(state, marker)
                    _ready(state, marker, browser)

        server = DesktopServer(uvicorn.Config(app, host=HOST, port=port, access_log=False))
        server.run(sockets=[listener])
        if not server.started:
            raise LaunchError("工作台未完成启动，请检查服务日志。")


def main() -> int:
    parser = argparse.ArgumentParser(description="Start the MeowAI local workbench")
    parser.add_argument("--state-dir", type=Path, default=default_state_dir().parent / "live-1.0")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--mode", choices=("auto", "local", "connected"), default="auto")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    try:
        launch(args.state_dir.absolute(), args.port, args.mode, not args.no_browser)
    except LaunchError as exc:
        print(f"MeowAI: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"MeowAI: {type(exc).__name__}，请核对本机目录权限、数据库与桥接配置。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
