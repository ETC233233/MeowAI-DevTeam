"""Automated tests for DeepSeek official GET /user/balance collector & BudgetGate integration."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import multiprocessing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from meowteam.budget import BudgetGate
from meowteam.deepseek_collector import (
    DEEPSEEK_COLLECTOR_SOURCE,
    DeepSeekBalanceCollector,
    parse_deepseek_balance_payload,
)
from meowteam.protocol import TaskInput
from meowteam.quota_center import (
    CorruptObservationFileError,
    read_quota_center,
    update_signed_pool_observation,
    write_signed_observations,
)
from meowteam.store import Store

TEST_SECRET = b"deepseek-collector-test-secret-01"
TEST_API_KEY = "sk-deepseek-test-key-not-real"


def _mp_worker_update_pool(obs_path_str: str, pool: str, secret: bytes, iterations: int, error_queue) -> None:
    """Top-level picklable worker for Windows spawn multiprocessing tests (F3)."""
    obs_path = Path(obs_path_str)
    now_iso = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc).isoformat()
    try:
        for i in range(iterations):
            if pool == "deepseek":
                row = {
                    "checked_at": now_iso,
                    "source": DEEPSEEK_COLLECTOR_SOURCE,
                    "currency": "CNY",
                    "is_available": True,
                    "balance_cny": f"{100 + i}.00",
                    "account_binding": {"api_account_id": "ds-mp-1"},
                }
            else:
                row = {
                    "checked_at": now_iso,
                    "source": "collector:antigravity_usage",
                    "five_hour_pct": 80,
                    "weekly_pct": 80,
                    "seq": i,
                }
            update_signed_pool_observation(obs_path, pool, row, secret)
    except Exception as exc:  # pragma: no cover - surfaced via queue
        error_queue.put(f"{type(exc).__name__}: {exc}")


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

    def _make_gate(
        self,
        config: dict | None = None,
        *,
        secret: bytes | None = TEST_SECRET,
        collector_keys: dict[str, bytes] | None = None,
        bind_deepseek_account: str | None = "ds-1",
    ) -> BudgetGate:
        gate = BudgetGate(
            self.budget_db,
            self.obs_path,
            config=config,
            clock=self._clock_ts,
            collector_secret=secret,
            collector_keys=collector_keys,
        )
        self.addCleanup(gate.close)
        if bind_deepseek_account is not None:
            gate.register_account_binding(
                assignee="deepseek",
                pool="deepseek",
                account_id=bind_deepseek_account,
                confirmed_by="owner",
                note="Test owner binding",
            )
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
        self.assertTrue(res["persisted"])
        self.assertEqual(res["target_total"], "110.05")
        # F2: Collector never self-certifies CONNECTED; Owner binding in SQLite is trust root
        self.assertEqual(res["connection_status"], "UNVERIFIED_BY_OWNER")
        self.assertEqual(seen[0]["path"], "/user/balance")
        self.assertEqual(seen[0]["auth"], f"Bearer {TEST_API_KEY}")

        # Verify both deepseek and preserved gemini are valid snapshots
        center = {g["id"]: g for g in read_quota_center(self.obs_path, now=self.now, collector_secret=TEST_SECRET)["groups"]}
        self.assertEqual(center["gemini"]["status"], "snapshot")
        self.assertEqual(center["deepseek"]["status"], "snapshot")
        self.assertEqual(center["deepseek"]["source"], DEEPSEEK_COLLECTOR_SOURCE)
        self.assertEqual(center["deepseek"]["account_binding"]["api_account_id"], "ds-acct-001")

        # End-to-end Store.claim for deepseek succeeds through BudgetGate once Owner confirms binding
        gate = self._make_gate(bind_deepseek_account="ds-acct-001")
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

        gate_cny = self._make_gate(config={"deepseek_currency": "CNY"}, bind_deepseek_account="ds-1")
        for i in range(3):
            r = gate_cny.reserve(assignee="deepseek", execution_id=f"dec-{i}", estimated_cost=Decimal("0.1"))
            self.assertTrue(r["allow"], f"reserve {i} should succeed with exact Decimal 0.30")
        r4 = gate_cny.reserve(assignee="deepseek", execution_id="dec-3", estimated_cost=Decimal("0.1"))
        self.assertFalse(r4["allow"])
        self.assertEqual(r4["code"], "QUOTA_EXHAUSTED")

        # Currency mismatch: Gate configured for USD rejects CNY-targeted observation
        gate_usd_mismatch = self._make_gate(config={"deepseek_currency": "USD"}, bind_deepseek_account="ds-1")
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
        r_usd_ok = gate_usd_mismatch.preflight(assignee="deepseek", estimated_cost=Decimal("1.0"))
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
        gate = self._make_gate(bind_deepseek_account="ds-1")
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
        gate = self._make_gate(config={"deepseek_currency": "CNY"}, bind_deepseek_account="ds-1")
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
        gate = self._make_gate(bind_deepseek_account="ds-1")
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
        gate_wrong = self._make_gate(secret=b"wrong-verifier-secret-key-99", bind_deepseek_account="ds-1")
        r_bad_sig = gate_wrong.preflight(assignee="deepseek")
        self.assertFalse(r_bad_sig["allow"])
        self.assertEqual(r_bad_sig["code"], "QUOTA_UNVERIFIED")

        # Advance clock past ttl_seconds=120 without refreshing -> QUOTA_STALE
        gate = self._make_gate(bind_deepseek_account="ds-1")
        self.assertTrue(gate.preflight(assignee="deepseek")["allow"])
        self.now = self.now + timedelta(seconds=121)
        r_expired = gate.preflight(assignee="deepseek")
        self.assertFalse(r_expired["allow"])
        self.assertEqual(r_expired["code"], "QUOTA_STALE")

        # Periodic refresh restores fresh TTL
        slept: list[float] = []
        results = collector.run_cycles(
            2,
            sleep_fn=lambda s: (slept.append(s), setattr(self, "now", self.now + timedelta(seconds=s))),
        )
        self.assertEqual(len(results), 2)
        self.assertEqual(slept, [60])
        self.assertTrue(gate.preflight(assignee="deepseek")["allow"])

    def test_f2_owner_account_binding_trust_root_attack_scenarios(self):
        ok_payload = {
            "is_available": True,
            "balance_infos": [{"currency": "CNY", "total_balance": "99.00"}],
        }

        # Attack 1: Both api_account_id and agent_account_id set to the same forged value,
        # WITHOUT any Owner-confirmed row in SQLite account_bindings -> MUST DENY
        c_forged = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="forged-same-id",
            agent_account_id="forged-same-id",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        res = c_forged.fetch_once()
        self.assertTrue(res["ok"])
        self.assertEqual(res["connection_status"], "UNVERIFIED_BY_OWNER")
        gate_no_bind = self._make_gate(bind_deepseek_account=None)
        r_attack1 = gate_no_bind.preflight(assignee="deepseek")
        self.assertFalse(r_attack1["allow"])
        self.assertEqual(r_attack1["code"], "QUOTA_UNVERIFIED")
        self.assertIn("NOT_CONNECTED", r_attack1["reason"])

        # Attack 2: Legacy signed observation WITHOUT account_binding -> MUST DENY even if Owner binding exists
        gate_bound = self._make_gate(bind_deepseek_account="ds-owner-acct")
        write_signed_observations(self.obs_path, {
            "deepseek": {
                "checked_at": self.now.isoformat(),
                "source": DEEPSEEK_COLLECTOR_SOURCE,
                "currency": "CNY",
                "is_available": True,
                "balance_cny": "99.00",
                "connection_status": "CONNECTED",  # forged self-assertion
            }
        }, TEST_SECRET)
        r_attack2 = gate_bound.preflight(assignee="deepseek")
        self.assertFalse(r_attack2["allow"])
        self.assertEqual(r_attack2["code"], "QUOTA_UNVERIFIED")

        # Attack 3: Signed observation api_account_id != Owner-confirmed account_id -> MUST DENY
        c_other = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-attacker-acct",
            agent_account_id="ds-attacker-acct",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        c_other.fetch_once()
        r_attack3 = gate_bound.preflight(assignee="deepseek")
        self.assertFalse(r_attack3["allow"])
        self.assertEqual(r_attack3["code"], "QUOTA_UNVERIFIED")

        # Valid: Signed observation api_account_id matches Owner-confirmed account_id -> ALLOW
        c_valid = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-owner-acct",
            agent_account_id=None,
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        c_valid.fetch_once()
        self.assertTrue(gate_bound.preflight(assignee="deepseek")["allow"])

        # Attack 4: Owner revokes binding -> MUST DENY immediately
        rev = gate_bound.revoke_account_binding(assignee="deepseek", revoked_by="owner")
        self.assertTrue(rev["revoked"])
        r_attack4 = gate_bound.preflight(assignee="deepseek")
        self.assertFalse(r_attack4["allow"])
        self.assertEqual(r_attack4["code"], "QUOTA_UNVERIFIED")

    def test_f3_multiprocess_concurrency_corrupt_json_and_atomic_interruption(self):
        # 1. Two real OS processes concurrently updating DIFFERENT pools (deepseek & gemini)
        ctx = multiprocessing.get_context("spawn")
        err_q = ctx.Queue()
        p1 = ctx.Process(
            target=_mp_worker_update_pool,
            args=(str(self.obs_path), "deepseek", TEST_SECRET, 20, err_q),
        )
        p2 = ctx.Process(
            target=_mp_worker_update_pool,
            args=(str(self.obs_path), "gemini", TEST_SECRET, 20, err_q),
        )
        p1.start()
        p2.start()
        p1.join(timeout=30)
        p2.join(timeout=30)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(p2.exitcode, 0)
        self.assertTrue(err_q.empty(), f"worker error: {err_q.get() if not err_q.empty() else ''}")

        center = {
            g["id"]: g
            for g in read_quota_center(self.obs_path, now=self.now, collector_secret=TEST_SECRET)["groups"]
        }
        self.assertEqual(center["deepseek"]["status"], "snapshot")
        self.assertEqual(center["gemini"]["status"], "snapshot")

        # 2. Two real OS processes concurrently updating the SAME pool (deepseek)
        p3 = ctx.Process(
            target=_mp_worker_update_pool,
            args=(str(self.obs_path), "deepseek", TEST_SECRET, 15, err_q),
        )
        p4 = ctx.Process(
            target=_mp_worker_update_pool,
            args=(str(self.obs_path), "deepseek", TEST_SECRET, 15, err_q),
        )
        p3.start()
        p4.start()
        p3.join(timeout=30)
        p4.join(timeout=30)
        self.assertEqual(p3.exitcode, 0)
        self.assertEqual(p4.exitcode, 0)
        self.assertTrue(err_q.empty())
        center2 = {
            g["id"]: g
            for g in read_quota_center(self.obs_path, now=self.now, collector_secret=TEST_SECRET)["groups"]
        }
        self.assertEqual(center2["deepseek"]["status"], "snapshot")
        self.assertEqual(center2["gemini"]["status"], "snapshot")

        # 3. Atomic write interruption (os/Path.replace fails) leaves prior valid file untouched
        before_bytes = self.obs_path.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("simulated crash during rename")):
            with self.assertRaises(OSError):
                update_signed_pool_observation(
                    self.obs_path,
                    "deepseek",
                    {
                        "checked_at": self.now.isoformat(),
                        "source": DEEPSEEK_COLLECTOR_SOURCE,
                        "currency": "CNY",
                        "balance_cny": "1.00",
                    },
                    TEST_SECRET,
                )
        self.assertEqual(self.obs_path.read_bytes(), before_bytes)

        # 4. Corrupt JSON raises CorruptObservationFileError, fails closed, and preserves original bytes
        corrupt = b'{"deepseek": [broken'
        self.obs_path.write_bytes(corrupt)
        with self.assertRaises(CorruptObservationFileError):
            update_signed_pool_observation(
                self.obs_path,
                "deepseek",
                {"checked_at": self.now.isoformat(), "source": DEEPSEEK_COLLECTOR_SOURCE},
                TEST_SECRET,
            )
        self.assertEqual(self.obs_path.read_bytes(), corrupt)

        # 5. Unreadable file raises CorruptObservationFileError without wiping
        with patch.object(Path, "read_bytes", side_effect=OSError("simulated read error")):
            with self.assertRaises(CorruptObservationFileError):
                update_signed_pool_observation(
                    self.obs_path,
                    "deepseek",
                    {"checked_at": self.now.isoformat(), "source": DEEPSEEK_COLLECTOR_SOURCE},
                    TEST_SECRET,
                )
        self.assertEqual(self.obs_path.read_bytes(), corrupt)

    def test_f4_write_failure_reporting_resilience_and_hmac_key_rotation(self):
        # 1. Write error during fetch_once -> ok=False, persisted=False, stale_warning present
        ok_payload = {
            "is_available": True,
            "balance_infos": [{"currency": "CNY", "total_balance": "40.00"}],
        }
        collector = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=TEST_SECRET,
            observations_path=self.obs_path,
            api_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        with patch("meowteam.deepseek_collector.update_signed_pool_observation", side_effect=OSError("disk full")):
            res_fail = collector.fetch_once()
        self.assertFalse(res_fail["ok"])
        self.assertFalse(res_fail["persisted"])
        self.assertIn("OSError", res_fail["persist_error"])
        self.assertIsNotNone(res_fail["stale_warning"])

        # 2. run_cycles survives transient error in cycle 1 and recovers in cycle 2
        call_count = {"n": 0}

        def flaky_update(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise OSError("transient lock error")
            return update_signed_pool_observation(*args, **kwargs)

        with patch("meowteam.deepseek_collector.update_signed_pool_observation", side_effect=flaky_update):
            results = collector.run_cycles(2, sleep_fn=lambda _: None)
        self.assertEqual(len(results), 2)
        self.assertFalse(results[0]["ok"])
        self.assertFalse(results[0]["persisted"])
        self.assertTrue(results[1]["ok"])
        self.assertTrue(results[1]["persisted"])

        # 3. HMAC key_id rotation with multi-key collector_keys
        k1_secret = b"rotation-key-v1-secret-bytes-01"
        k2_secret = b"rotation-key-v2-secret-bytes-02"
        c_k1 = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=k1_secret,
            key_id="k1",
            observations_path=self.obs_path,
            api_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        self.assertTrue(c_k1.fetch_once()["ok"])

        # Gate with keyring {"k1", "k2"} accepts k1
        gate_ring = self._make_gate(
            secret=None,
            collector_keys={"k1": k1_secret, "k2": k2_secret},
            bind_deepseek_account="ds-1",
        )
        self.assertTrue(gate_ring.preflight(assignee="deepseek")["allow"])

        # Gate after retiring k1 rejects k1-signed observation (QUOTA_UNVERIFIED)
        gate_k2_only = self._make_gate(
            secret=None,
            collector_keys={"k2": k2_secret},
            bind_deepseek_account="ds-1",
        )
        r_retired = gate_k2_only.preflight(assignee="deepseek")
        self.assertFalse(r_retired["allow"])
        self.assertEqual(r_retired["code"], "QUOTA_UNVERIFIED")

        # Collector rotates to k2 -> accepted by gate_k2_only
        c_k2 = DeepSeekBalanceCollector(
            api_key=TEST_API_KEY,
            collector_secret=k2_secret,
            key_id="k2",
            observations_path=self.obs_path,
            api_account_id="ds-1",
            clock=self._clock_dt,
            fetcher=lambda *a, **kw: ok_payload,
        )
        self.assertTrue(c_k2.fetch_once()["ok"])
        self.assertTrue(gate_k2_only.preflight(assignee="deepseek")["allow"])


if __name__ == "__main__":
    unittest.main()
