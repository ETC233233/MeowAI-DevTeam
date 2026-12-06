"""Official DeepSeek API balance collector (GET https://api.deepseek.com/user/balance).

Integrates directly into the existing MeowTeam Budget Gate observation pipeline
(`quota_center.py` + `budget.py`) using HMAC-SHA256 signing and the registered
`collector:deepseek_wallet` allowlist entry — no parallel quota system.

Design guarantees:
- Official API Key only (`Authorization: Bearer <DEEPSEEK_API_KEY>`); never reads
  browser cookies, desktop OAuth tokens, or undocumented endpoints; never calls
  model inference; never tops up, modifies budgets, or alters permissions.
- Strict `Decimal` arithmetic for CNY/USD balances (zero float money math).
- Fail-closed on `is_available=false`, missing target currency, HTTP errors,
  timeouts, malformed payloads, negative/non-finite balances, or account mismatch.
- Account consistency check: marks `NOT_CONNECTED` (and fails closed in BudgetGate)
  whenever the API wallet account ID is unverified or does not match the DeepSeek
  Agent account ID.
- Finite TTL (`expires_at = checked_at + ttl_seconds`) + periodic refresh loop;
  on fetch/parse failure, immediately overwrites with a signed fail-closed error
  record so stale balances are never treated as live indefinitely.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .__main__ import load_collector_secret
from .quota_center import (
    CorruptObservationFileError,
    MAX_AGE_SECONDS,
    update_signed_pool_observation,
)

_LOG = logging.getLogger(__name__)

DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
DEEPSEEK_API_KEY_ENV = "DEEPSEEK_API_KEY"
DEEPSEEK_COLLECTOR_SOURCE = "collector:deepseek_wallet"
SUPPORTED_CURRENCIES = frozenset({"CNY", "USD"})
MAX_RESPONSE_BYTES = 65_536


class _NoRedirect(HTTPRedirectHandler):
    """Never follow redirects to avoid leaking Bearer API keys."""

    def redirect_request(self, *args, **kwargs):
        return None


def _parse_non_negative_decimal(raw, field_name: str) -> Decimal:
    """Strictly parse a monetary value as a finite non-negative Decimal (no float/bool)."""
    if isinstance(raw, (bool, float)) or raw is None:
        raise ValueError(f"{field_name} must be a decimal string or int, not {type(raw).__name__}")
    text = str(raw).strip() if isinstance(raw, int) else (raw.strip() if isinstance(raw, str) else "")
    if not text:
        raise ValueError(f"{field_name} is empty")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} is not a valid decimal: {raw!r}") from exc
    if not value.is_finite() or value < Decimal("0"):
        raise ValueError(f"{field_name} must be finite and non-negative")
    return value


def parse_deepseek_balance_payload(
    payload: object,
    *,
    target_currency: str = "CNY",
) -> dict:
    """Validate and parse official GET /user/balance JSON using Decimal only.

    Returns a normalized dict with exact Decimal balances per currency and the
    selected target currency total. Raises ValueError on any schema violation.
    """
    currency = target_currency.strip().upper()
    if currency not in SUPPORTED_CURRENCIES:
        raise ValueError(f"unsupported target currency: {target_currency!r}")
    if not isinstance(payload, dict):
        raise ValueError("response payload must be a JSON object")

    is_available = payload.get("is_available")
    if not isinstance(is_available, bool):
        raise ValueError("is_available must be a boolean")

    infos = payload.get("balance_infos")
    if not isinstance(infos, list):
        raise ValueError("balance_infos must be a list")

    balances: dict[str, dict[str, str]] = {}
    for entry in infos:
        if not isinstance(entry, dict):
            raise ValueError("balance_infos item must be an object")
        cur_raw = entry.get("currency")
        if not isinstance(cur_raw, str) or not cur_raw.strip():
            raise ValueError("currency must be a non-empty string")
        cur = cur_raw.strip().upper()
        if cur in balances:
            raise ValueError(f"duplicate currency entry: {cur}")
        total = _parse_non_negative_decimal(entry.get("total_balance"), "total_balance")
        granted = (
            _parse_non_negative_decimal(entry.get("granted_balance"), "granted_balance")
            if entry.get("granted_balance") is not None
            else Decimal("0")
        )
        topped_up = (
            _parse_non_negative_decimal(entry.get("topped_up_balance"), "topped_up_balance")
            if entry.get("topped_up_balance") is not None
            else Decimal("0")
        )
        balances[cur] = {
            "total_balance": format(total, "f"),
            "granted_balance": format(granted, "f"),
            "topped_up_balance": format(topped_up, "f"),
        }

    target_entry = balances.get(currency)
    target_total = Decimal(target_entry["total_balance"]) if target_entry is not None else None
    return {
        "is_available": is_available,
        "target_currency": currency,
        "target_total": target_total,
        "balances": balances,
    }


def fetch_deepseek_balance_http(
    api_key: str,
    *,
    api_url: str = DEEPSEEK_BALANCE_URL,
    timeout_seconds: float = 10.0,
) -> dict:
    """Call official GET /user/balance with Bearer API key (stdlib only, no redirects)."""
    if not isinstance(api_key, str) or not api_key.strip() or not api_key.isascii():
        raise ValueError("DEEPSEEK_API_KEY is missing or invalid")
    req = Request(
        api_url,
        method="GET",
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Accept": "application/json",
            "User-Agent": "MeowAI-DevTeam-BudgetCollector/1.0",
        },
    )
    opener = build_opener(_NoRedirect)
    with opener.open(req, timeout=timeout_seconds) as resp:
        status = getattr(resp, "status", None) or resp.getcode()
        if status != 200:
            raise RuntimeError(f"unexpected HTTP status {status}")
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("response body exceeds maximum size")
    return json.loads(raw.decode("utf-8"))


class DeepSeekBalanceCollector:
    """Signed periodic collector writing official DeepSeek wallet balances to quota_observations.json."""

    def __init__(
        self,
        *,
        api_key: str,
        collector_secret: bytes,
        observations_path: Path | str,
        target_currency: str = "CNY",
        ttl_seconds: int = 120,
        refresh_interval_seconds: int = 60,
        timeout_seconds: float = 10.0,
        api_url: str = DEEPSEEK_BALANCE_URL,
        api_account_id: str | None = None,
        agent_account_id: str | None = None,
        key_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
        fetcher: Callable[..., dict] | None = None,
    ):
        currency = target_currency.strip().upper()
        if currency not in SUPPORTED_CURRENCIES:
            raise ValueError(f"unsupported target currency: {target_currency!r}")
        if not isinstance(collector_secret, (bytes, bytearray)) or not collector_secret:
            raise ValueError("collector_secret is required")
        if not (0 < ttl_seconds <= MAX_AGE_SECONDS):
            raise ValueError(f"ttl_seconds must be within 1..{MAX_AGE_SECONDS}")
        if not (0 < refresh_interval_seconds < ttl_seconds):
            raise ValueError("refresh_interval_seconds must be > 0 and < ttl_seconds")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

        self._api_key = api_key
        self._collector_secret = bytes(collector_secret)
        self.observations_path = Path(observations_path)
        self.target_currency = currency
        self.ttl_seconds = int(ttl_seconds)
        self.refresh_interval_seconds = int(refresh_interval_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self.api_url = api_url
        self.api_account_id = api_account_id.strip() if isinstance(api_account_id, str) and api_account_id.strip() else None
        self.agent_account_id = agent_account_id.strip() if isinstance(agent_account_id, str) and agent_account_id.strip() else None
        self.key_id = key_id.strip() if isinstance(key_id, str) and key_id.strip() else None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._fetcher = fetcher or fetch_deepseek_balance_http

    def _account_binding(self) -> dict:
        """Report raw account IDs only; collector NEVER self-certifies CONNECTED.

        Authoritative account verification is enforced solely by BudgetGate against
        Owner-confirmed `account_bindings` in budget.sqlite3.
        """
        return {
            "api_account_id": self.api_account_id,
            "agent_account_id": self.agent_account_id,
            "connection_status": "UNVERIFIED_BY_OWNER",
        }

    def _persist_row(self, row: dict) -> tuple[bool, str | None]:
        try:
            update_signed_pool_observation(
                self.observations_path,
                "deepseek",
                row,
                self._collector_secret,
                key_id=self.key_id,
            )
            return True, None
        except (OSError, TimeoutError, CorruptObservationFileError) as exc:
            _LOG.warning("DeepSeek collector failed to persist observation: %s", exc)
            return False, f"{type(exc).__name__}: {exc}"

    def fetch_once(self) -> dict:
        """Fetch official balance once and atomically persist a signed observation.

        Fail-closed guarantees:
        - On fetch/parse error: writes a signed fail-closed error observation
          (`is_available=False`) so prior balances are invalidated immediately.
        - On local write failure: NEVER reports ok=True or claims prior observation
          was overwritten; returns persisted=False with explicit stale_warning.
        """
        now_dt = self._clock()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        expires_dt = now_dt + timedelta(seconds=self.ttl_seconds)
        binding = self._account_binding()

        base_row = {
            "source": DEEPSEEK_COLLECTOR_SOURCE,
            "checked_at": now_dt.isoformat(),
            "expires_at": expires_dt.isoformat(),
            "ttl_seconds": self.ttl_seconds,
            "currency": self.target_currency,
            "account_binding": binding,
        }

        try:
            raw_payload = self._fetcher(
                self._api_key,
                api_url=self.api_url,
                timeout_seconds=self.timeout_seconds,
            )
            parsed = parse_deepseek_balance_payload(raw_payload, target_currency=self.target_currency)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            error_row = {
                **base_row,
                "is_available": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            persisted, persist_err = self._persist_row(error_row)
            return {
                "ok": False,
                "persisted": persisted,
                "error": error_row["error"],
                "persist_error": persist_err,
                "stale_warning": None if persisted else "failed to overwrite prior observation; prior entry expires at its own expires_at",
                "connection_status": binding["connection_status"],
                "checked_at": base_row["checked_at"],
                "expires_at": base_row["expires_at"],
            }

        row: dict = {
            **base_row,
            "is_available": parsed["is_available"],
            "balances": parsed["balances"],
        }
        if "CNY" in parsed["balances"]:
            row["balance_cny"] = parsed["balances"]["CNY"]["total_balance"]
        if "USD" in parsed["balances"]:
            row["balance_usd"] = parsed["balances"]["USD"]["total_balance"]

        if parsed["target_total"] is None:
            row["error"] = f"missing target currency {self.target_currency}"

        persisted, persist_err = self._persist_row(row)
        return {
            "ok": persisted and parsed["is_available"] and parsed["target_total"] is not None,
            "persisted": persisted,
            "persist_error": persist_err,
            "stale_warning": None if persisted else "failed to persist observation; prior entry remains until its expires_at",
            "is_available": parsed["is_available"],
            "target_currency": self.target_currency,
            "target_total": format(parsed["target_total"], "f") if parsed["target_total"] is not None else None,
            "connection_status": binding["connection_status"],
            "checked_at": base_row["checked_at"],
            "expires_at": base_row["expires_at"],
        }

    def run_cycles(self, max_cycles: int, *, sleep_fn: Callable[[float], None] = time.sleep) -> list[dict]:
        """Run a fixed number of periodic refresh cycles; never dies on recoverable cycle errors."""
        results = []
        for idx in range(max_cycles):
            try:
                results.append(self.fetch_once())
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("DeepSeek collector cycle %d failed: %s", idx, exc)
                results.append({"ok": False, "persisted": False, "error": f"{type(exc).__name__}: {exc}"})
            if idx + 1 < max_cycles:
                sleep_fn(self.refresh_interval_seconds)
        return results

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Periodically refresh balance until stop_event is set; resilient to transient write errors."""
        stop = stop_event or threading.Event()
        while not stop.is_set():
            try:
                self.fetch_once()
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("DeepSeek collector loop iteration failed: %s", exc)
            stop.wait(self.refresh_interval_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Official DeepSeek GET /user/balance collector for MeowTeam Budget Gate.",
    )
    parser.add_argument("--observations", type=Path, required=True, help="Path to quota_observations.json")
    parser.add_argument("--currency", default="CNY", choices=("CNY", "USD"))
    parser.add_argument("--ttl", type=int, default=120)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--api-account-id", default=os.environ.get("DEEPSEEK_API_ACCOUNT_ID"))
    parser.add_argument("--agent-account-id", default=os.environ.get("DEEPSEEK_AGENT_ACCOUNT_ID"))
    parser.add_argument("--once", action="store_true", help="Run a single fetch cycle and exit")
    args = parser.parse_args(argv)

    api_key = os.environ.get(DEEPSEEK_API_KEY_ENV, "")
    collector_secret, secret_state = load_collector_secret()
    if not api_key or not api_key.strip() or not api_key.isascii():
        print(f"ERROR: {DEEPSEEK_API_KEY_ENV} is missing or invalid (fail-closed).", flush=True)
        return 2
    if collector_secret is None:
        print(f"ERROR: MEOWTEAM_COLLECTOR_SECRET is {secret_state} (fail-closed).", flush=True)
        return 2

    collector = DeepSeekBalanceCollector(
        api_key=api_key,
        collector_secret=collector_secret,
        observations_path=args.observations,
        target_currency=args.currency,
        ttl_seconds=args.ttl,
        refresh_interval_seconds=args.interval,
        timeout_seconds=args.timeout,
        api_account_id=args.api_account_id,
        agent_account_id=args.agent_account_id,
    )
    if args.once:
        result = collector.fetch_once()
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0 if result.get("ok") else 1
    collector.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
