"""Automated tests for DeepSeek official GET /user/balance collector & BudgetGate integration."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

from meowteam.budget import BudgetGate
from meowteam.deepseek_collector import (
    DEEPSEEK_COLLECTOR_SOURCE,
    DeepSeekBalanceCollector,
    parse_deepseek_balance_payload,
)
from meowteam.protocol import TaskInput
from meowteam.quota_center import read_quota_center, write_signed_observations
from meowteam.store import Problem, Store

TEST_SECRET = b"deepseek-collector-test-secret-01"
TEST_API_KEY = "sk-deepseek-test-key-not-real"


def _make_fake_deepseek_server(response_factory):
    """Spin up a local HTTP server mimicking GET /user/balance."""
    seen_headers: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            seen_headers.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
            })
            status, body = response_factory()
            raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, seen_headers


class DeepSeekCollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obs_path = self.root / "quota_observations.json"
        self.budget_db = self.root / "budget.sqlite3"
        self.now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)

    def _clock_dt(self) -> datetime:
        return self.now

    def _clock_ts(self) -> float:
        return self.now.timestamp()

    def _make_gate(self, config: dict | None = None, *, secret: bytes | None = TEST_SECRET) -> BudgetGate:
        gate = BudgetGate(
            self.budget_db,
            self.obs_path,
            config=config,
            clock=self._clock_ts,
            collector_secret=secret,
        )
        self.addCleanup(gate.close)
        return gate

    def test_normal_cny_http_response_and_store_claim_integration(self):
        payload = {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "CNY",
                    "total_balance": "110.05",
                    "granted_balance": "10.00",
                    "topped_up_balance": "100.05",
                }
            ],
        }
        server, thread, seen = _make_fake_deepseek_server(lambda: (200, payload))
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=3)))
        port = server.server_address[1]

        # Pre-seed another pool (gemini) to verify updating deepseek preserves other pools
        write_signed_observations(self.obs_path, {
            "gemini": {
                "checked_at": self.now.isoformat(),
                "source": "collector:antigravity_usage",
                "five_hour_pct": 80,
                "weekly_pct": 80,
            }
        }, TEST_SECRET)

        collector = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            target_currency="CNY",
            ttl_seconds=120,
            refresh_interval_seconds=60,
            api_url=f"http://127.0.0.1:{port}/user/balance",
            api_account_id="ds-acct-001",
            agent_account_id="ds-acct-001",
            clock=self._clock_dt,
        )
        res = collector.fetch_once()
        self.assertTrue(res["ok"])
        self.assertEqual(res["target_total"], "110.05")
        self.assertEqual(res["connection_status"], "CONNECTED")
        self.assertEqual(seen[0]["path"], "/user/balance")
        self.assertEqual(seen[0]["auth"], f"Bearer {TEST_API_KEY}")

        # Verify both deepseek and preserved gemini are valid snapshots
        center = {g["id"]: g for g in read_quota_center(self.obs_path, now=self.now, collector_secret=TEST_SECRET)["groups"]}
        self.assertEqual(center["gemini"]["status"], "snapshot")
        self.assertEqual(center["deepseek"]["status"], "snapshot")
        self.assertEqual(center["deepseek"]["source"], DEEPSEEK_COLLECTOR_SOURCE)
        self.assertEqual(center["deepseek"]["connection_status"], "CONNECTED")

        # End-to-end Store.claim for deepseek succeeds through BudgetGate
        gate = self._make_gate()
        store = Store(self.root / "meowteam.sqlite3", budget_gate=gate)
        self.addCleanup(store.close)
        store.create("leader", TaskInput(
            objective="DeepSeek collector test",
            context="Synthetic test",
            acceptance_criteria=["Pass gate"],
            assignee="deepseek",
        ))
        claimed_task, _run_id = store.claim("deepseek", 90, runner="bridge")
        self.assertEqual(claimed_task["status"], "running")

    def test_multi_currency_cny_and_usd_decimal_precision(self):
        multi_payload = {
            "is_available": True,
            "balance_infos": [
                {"currency": "CNY", "total_balance": "0.30", "granted_balance": "0.00", "topped_up_balance": "0.30"},
                {"currency": "USD", "total_balance": "12.50", "granted_balance": "2.50", "topped_up_balance": "10.00"},
            ],
        }
        # CNY mode: exact Decimal arithmetic (0.10 + 0.10 + 0.10 == 0.30, 4th fails)
        cny_collector = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            target_currency="CNY",
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: multi_payload,
        )
        self.assertTrue(cny_collector.fetch_once()["ok"])

        gate_cny = self._make_gate(config={"deepseek_currency": "CNY"})
        for i in range(3):
            r = gate_cny.reserve(assignee="deepseek", execution_id=f"dec-{i}", estimated_cost=0.1)
            self.assertTrue(r["allow"], f"reserve {i} should succeed with exact Decimal 0.30")
        r4 = gate_cny.reserve(assignee="deepseek", execution_id="dec-3", estimated_cost=0.1)
        self.assertFalse(r4["allow"])
        self.assertEqual(r4["code"], "QUOTA_EXHAUSTED")

        # Currency mismatch: Gate configured for USD rejects CNY-targeted observation
        gate_usd_mismatch = self._make_gate(config={"deepseek_currency": "USD"})
        r_mis = gate_usd_mismatch.preflight(assignee="deepseek")
        self.assertFalse(r_mis["allow"])
        self.assertEqual(r_mis["code"], "QUOTA_UNKNOWN")

        # USD mode: collector targets USD and Gate configured for USD allows
        usd_collector = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            target_currency="USD",
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: multi_payload,
        )
        res_usd = usd_collector.fetch_once()
        self.assertTrue(res_usd["ok"])
        self.assertEqual(res_usd["target_total"], "12.50")
        r_usd_ok = gate_usd_mismatch.preflight(assignee="deepseek", estimated_cost=1.0)
        self.assertTrue(r_usd_ok["allow"])

    def test_is_available_false_and_zero_balance_fail_closed(self):
        # is_available=False even with positive balance -> QUOTA_EXHAUSTED
        collector_unavail = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: {
                "is_available": False,
                "balance_infos": [{"currency": "CNY", "total_balance": "100.00"}],
            },
        )
        res = collector_unavail.fetch_once()
        self.assertFalse(res["ok"])
        gate = self._make_gate()
        r1 = gate.preflight(assignee="deepseek")
        self.assertFalse(r1["allow"])
        self.assertEqual(r1["code"], "QUOTA_EXHAUSTED")

        # Zero balance -> QUOTA_EXHAUSTED
        collector_zero = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "0.00"}],
            },
        )
        collector_zero.fetch_once()
        r2 = gate.preflight(assignee="deepseek")
        self.assertFalse(r2["allow"])
        self.assertEqual(r2["code"], "QUOTA_EXHAUSTED")

    def test_missing_cny_fails_closed(self):
        collector = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            target_currency="CNY",
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: {
                "is_available": True,
                "balance_infos": [{"currency": "USD", "total_balance": "20.00"}],
            },
        )
        res = collector.fetch_once()
        self.assertFalse(res["ok"])
        gate = self._make_gate(config={"deepseek_currency": "CNY"})
        r = gate.preflight(assignee="deepseek")
        self.assertFalse(r["allow"])
        self.assertEqual(r["code"], "QUOTA_UNKNOWN")

    def test_timeout_and_invalid_responses_invalidate_previous_balance(self):
        # First fetch succeeds
        ok_payload = {
            "is_available": True,
            "balance_infos": [{"currency": "CNY", "total_balance": "50.00"}],
        }
        collector_ok = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        self.assertTrue(collector_ok.fetch_once()["ok"])
        gate = self._make_gate()
        self.assertTrue(gate.preflight(assignee="deepseek")["allow"])

        # Subsequent timeout MUST immediately invalidate previous balance (fail-closed)
        def raise_timeout(*a, **kw):
            raise TimeoutError("connect timed out")

        collector_timeout = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=raise_timeout,
        )
        res_to = collector_timeout.fetch_once()
        self.assertFalse(res_to["ok"])
        self.assertIn("TimeoutError", res_to["error"])
        r_after_timeout = gate.preflight(assignee="deepseek")
        self.assertFalse(r_after_timeout["allow"])

        # Invalid payloads (float money, negative, NaN, missing is_available, duplicate currency)
        for bad in (
            "not-a-dict",
            {"is_available": "true", "balance_infos": []},
            {"is_available": True, "balance_infos": "bad"},
            {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": 10.5}]},
            {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "-1.00"}]},
            {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "NaN"}]},
            {"is_available": True, "balance_infos": [
                {"currency": "CNY", "total_balance": "10.00"},
                {"currency": "CNY", "total_balance": "20.00"},
            ]},
        ):
            with self.assertRaises(ValueError):
                parse_deepseek_balance_payload(bad)

    def test_signature_error_and_ttl_expiration_and_periodic_refresh(self):
        collector = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            ttl_seconds=120,
            refresh_interval_seconds=60,
            api_account_id="ds-1",
            agent_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "25.00"}],
            },
        )
        self.assertTrue(collector.fetch_once()["ok"])

        # Wrong collector_secret -> QUOTA_UNVERIFIED
        gate_wrong = self._make_gate(secret=b"wrong-verifier-secret-key-99")
        r_bad_sig = gate_wrong.preflight(assignee="deepseek")
        self.assertFalse(r_bad_sig["allow"])
        self.assertEqual(r_bad_sig["code"], "QUOTA_UNVERIFIED")

        # Advance clock past ttl_seconds=120 without refreshing -> QUOTA_STALE
        gate = self._make_gate()
        self.assertTrue(gate.preflight(assignee="deepseek")["allow"])
        self.now = self.now + timedelta(seconds=121)
        r_expired = gate.preflight(assignee="deepseek")
        self.assertFalse(r_expired["allow"])
        self.assertEqual(r_expired["code"], "QUOTA_STALE")

        # Periodic refresh restores fresh TTL
        slept: list[float] = []
        results = collector.run_cycles(2, sleep_fn=lambda s: (slept.append(s), setattr(self, "now", self.now + timedelta(seconds=s))))
        self.assertEqual(len(results), 2)
        self.assertEqual(slept, [60])
        self.assertTrue(gate.preflight(assignee="deepseek")["allow"])

    def test_account_mismatch_or_unconfirmed_marks_not_connected_and_fails_closed(self):
        # Missing agent_account_id -> NOT_CONNECTED
        c_missing = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-api-acct-A",
            agent_account_id=None,
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "99.00"}],
            },
        )
        res_missing = c_missing.fetch_once()
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["connection_status"], "NOT_CONNECTED")
        gate = self._make_gate()
        r1 = gate.preflight(assignee="deepseek")
        self.assertFalse(r1["allow"])
        self.assertEqual(r1["code"], "QUOTA_UNVERIFIED")
        self.assertIn("NOT_CONNECTED", r1["reason"])

        # Mismatched api_account_id vs agent_account_id -> NOT_CONNECTED
        c_mismatch = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-api-acct-A",
            agent_account_id="ds-harness-acct-B",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "99.00"}],
            },
        )
        res_mis = c_mismatch.fetch_once()
        self.assertFalse(res_mis["ok"])
        self.assertEqual(res_mis["connection_status"], "NOT_CONNECTED")
        r2 = gate.preflight(assignee="deepseek")
        self.assertFalse(r2["allow"])
        self.assertEqual(r2["code"], "QUOTA_UNVERIFIED")


if __name__ == "__main__":
    unittest.main()
