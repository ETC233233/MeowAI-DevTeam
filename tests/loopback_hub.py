"""Isolated loopback V1 Hub fixture for browser and stdio integration checks.

No external clients, account readers, production directories or AI runners.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
from unittest.mock import patch

import httpx
import uvicorn

from meowteam.unified import build_hub


@contextmanager
def isolated_hub(**options):
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory,
        socket.socket() as listener,
        patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith("MEOW")}, clear=True),
    ):
        os.environ["MEOW_ENABLE_TOAST"] = "0"
        root = Path(directory)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        owner = secrets.token_urlsafe(36)
        app = build_hub(
            (), port=port, state_dir=root / "state", require_default_leader=False,
            owner_token=owner, cockpit_brain_dir=root / "agy", cockpit_codex_dir=root / "codex",
            cockpit_deepseek_dir=root / "deepseek", **options,
        )
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 20
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise AssertionError("The isolated hub did not start")
                time.sleep(0.02)
            with httpx.Client(base_url=origin, headers={"Origin":origin}, trust_env=False, timeout=10) as client:
                yield app, client, owner
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise AssertionError("The isolated hub failed to stop")
