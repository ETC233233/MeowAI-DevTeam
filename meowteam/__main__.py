from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn

from .protocol import Config
from .server import build_app

COLLECTOR_SECRET_ENV = "MEOWTEAM_COLLECTOR_SECRET"
DEEPSEEK_CURRENCY_ENV = "MEOWTEAM_DEEPSEEK_CURRENCY"
MIN_COLLECTOR_SECRET_LEN = 16
SUPPORTED_DEEPSEEK_CURRENCIES = ("CNY", "USD")


def load_deepseek_currency(env: dict[str, str] | None = None) -> tuple[str | None, str]:
    """Read and validate optional MEOWTEAM_DEEPSEEK_CURRENCY (CNY or USD)."""
    source = os.environ if env is None else env
    raw = source.get(DEEPSEEK_CURRENCY_ENV)
    if raw is None:
        return None, "default"
    if not isinstance(raw, str):
        return None, "invalid"
    cleaned = raw.strip().upper()
    if cleaned not in SUPPORTED_DEEPSEEK_CURRENCIES:
        return None, "invalid"
    return cleaned, "configured"


def load_collector_secret(env: dict[str, str] | None = None) -> tuple[bytes | None, str]:
    """Read and validate MEOWTEAM_COLLECTOR_SECRET without ever logging its value.

    Invalid values (empty, whitespace-only, leading/trailing whitespace, non-ASCII,
    or shorter than 16 ASCII bytes) fail closed by returning (None, "invalid").
    """
    source = os.environ if env is None else env
    raw = source.get(COLLECTOR_SECRET_ENV)
    if raw is None:
        return None, "missing"
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or not raw.isascii()
        or len(raw) < MIN_COLLECTOR_SECRET_LEN
    ):
        return None, "invalid"
    return raw.encode("ascii"), "configured"


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Run MeowAI DevTeam on loopback.")
    parser.add_argument("--port", type=int, default=8765, choices=range(1024, 65536), metavar="1024–65535")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path(".meowteam"))
    arguments = parser.parse_args(argv)
    config = Config.model_validate_json(arguments.config.read_bytes()) if arguments.config else Config()
    currency_override, currency_state = load_deepseek_currency()
    if currency_state == "invalid":
        raise SystemExit(
            f"Invalid {DEEPSEEK_CURRENCY_ENV}: must be one of {', '.join(SUPPORTED_DEEPSEEK_CURRENCIES)}"
        )
    if currency_override is not None:
        config = config.model_copy(update={"deepseek_currency": currency_override})
    local = arguments.data_dir.resolve()
    collector_secret, secret_state = load_collector_secret()
    print(f"MeowAI DevTeam ({config.mode})  http://127.0.0.1:{arguments.port}/")
    print(f"Local role token file: {local / 'roles.local.json'}")
    if secret_state == "configured":
        print(f"Collector secret ({COLLECTOR_SECRET_ENV}): configured")
    else:
        print(f"Collector secret ({COLLECTOR_SECRET_ENV}): {secret_state} (fail-closed)")
    uvicorn.run(
        build_app(local, config, port=arguments.port, collector_secret=collector_secret),
        host="127.0.0.1", port=arguments.port, access_log=False,
    )


if __name__ == "__main__":
    main()
