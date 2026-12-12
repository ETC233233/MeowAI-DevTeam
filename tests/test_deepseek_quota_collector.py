"""Unit and end-to-end tests for official DeepSeek GET /user/balance collector and gates."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from meowteam.budget import BudgetGate
from meowteam.quota_center import read_quota_center, sign_observation, update_signed_pool_observation
from meowteam.v1.engine import EngineError, V1ControlEngine
from meowteam.v1.profiles import ModelProfilesRegistry, load_model_profiles
from meowteam.v1.quota_collector import (
    DEEPSEEK_API_KEY_ENV,
    collect_and_write_deepseek_observation,
    parse_deepseek_balance_payload,
    read_and_validate_pool_snapshot,
    write_signed_gemini_observations,
    wallet_query_status,
)
from scripts import collect_deepseek_quota

COLLECTOR_SECRET = b"deepseek-quota-collector-test-secret-0123456789"
TEST_API_KEY = "sk-deepseek-test-key-0001"


def _mp_write_gemini_worker(obs_path_str: str, secret: bytes, iterations: int, err_queue) -> None:
    """Top-level picklable worker for Windows spawn multiprocessing concurrent lock test."""
    try:
        obs_path = Path(obs_path_str)
        now_dt = datetime.now(timezone.utc)
        for i in range(iterations):
            write_signed_gemini_observations(
                obs_path,
                five_hour_pct=max(10.0, 90.0 - i),
                weekly_pct=80.0,
                secret=secret,
                account_ref="antigravity:mp-001",
                ttl_seconds=300.0,
                checked_at=now_dt,
            )
    except Exception as exc:  # pragma: no cover
        err_queue.put(f"gemini:{type(exc).__name__}:{exc}")


def _mp_write_deepseek_worker(obs_path_str: str, secret: bytes, api_key: str, iterations: int, err_queue) -> None:
    """Top-level picklable worker for Windows spawn multiprocessing concurrent lock test."""
    try:
        obs_path = Path(obs_path_str)
        now_dt = datetime.now(timezone.utc)
        for i in range(iterations):
            collect_and_write_deepseek_observation(
                obs_path,
                api_key=api_key,
                secret=secret,
                account_ref="deepseek:mp-wallet",
                ttl_seconds=300.0,
                checked_at=now_dt,
                fetcher=lambda *_a, bal=f"{20 + i}.00", **_kw: {
                    "is_available": True,
                    "balance_infos": [{"currency": "CNY", "total_balance": bal}],
                },
            )
    except Exception as exc:  # pragma: no cover
        err_queue.put(f"deepseek:{type(exc).__name__}:{exc}")


class _FakeClock:
    def __init__(self, start_ts: float) -> None:
        self.now = float(start_ts)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)

    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=timezone.utc)


def _make_deepseek_active_profiles() -> ModelProfilesRegistry:
    base = load_model_profiles()
    profiles = dict(base._profiles)
    ds = profiles["deepseek-v4.1-flash-1017"]
    profiles["deepseek-v4.1-flash-1017"] = type(ds)(
        provider=ds.provider,
        model_id=ds.model_id,
        pool=ds.pool,
        role=ds.role,
        status="ACTIVE",
        default_effort=ds.default_effort,
        supported_efforts=ds.supported_efforts,
        escalation=ds.escalation,
        allowed_task_types=ds.allowed_task_types,
        client_app=ds.client_app,
        display_name=ds.display_name,
        agentapi_model=ds.agentapi_model,
    )
    return ModelProfilesRegistry(
        schema_version=base.schema_version,
        phase=base.phase,
        active_route_models=(*base.active_route_models, "deepseek-v4.1-flash-1017"),
        profiles=profiles,
        qa_route_models=base.qa_route_models,
    )


def _start_mock_server(handler_fn):
    seen_requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            seen_requests.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "accept": self.headers.get("Accept"),
                }
            )
            handler_fn(self)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, seen_requests


class DeepSeekQuotaCollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obs_path = self.root / "quota-observations.json"
        self.clock = _FakeClock(1_796_800_000.0)
        self.engine = V1ControlEngine(
            self.root / "v1.sqlite3",
            profiles=_make_deepseek_active_profiles(),
            clock=self.clock,
            quota_observations_path=self.obs_path,
            collector_secret=COLLECTOR_SECRET,
            expected_pool_accounts={"deepseek": "deepseek:wallet"},
            pool_low_policies={"deepseek": {"max_slots": 1, "min_interval_seconds": 30.0}},
        )
        self.addCleanup(self.engine.close)
        self.gate = BudgetGate(
            self.root / "budget.sqlite3",
            self.obs_path,
            clock=self.clock,
            collector_secret=COLLECTOR_SECRET,
        )
        self.addCleanup(self.gate.close)

    def _new_task(self, title: str = "DeepSeek task") -> dict:
        return self.engine.create_task(actor="owner", objective=title, verify_cmd_id="test_resource_filters")

    def _collect_from_truncated_http_fixture(self, *, failed_attempts: int):
        attempts = 0

        def respond(handler):
            nonlocal attempts
            attempts += 1
            handler.send_response(200)
            if attempts <= failed_attempts:
                handler.send_header("Transfer-Encoding", "chunked")
                handler.end_headers()
                handler.wfile.write(b"40\r\nfixture-partial-body")
                handler.close_connection = True
                return
            body = b'{"is_available":true,"balance_infos":[{"currency":"CNY","total_balance":"19.50"}]}'
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        server, thread, requests = _start_mock_server(respond)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        result = collect_and_write_deepseek_observation(
            self.obs_path, api_key=TEST_API_KEY, secret=COLLECTOR_SECRET,
            checked_at=self.clock.dt(), timeout_seconds=3,
            api_url=f"http://127.0.0.1:{server.server_address[1]}/user/balance",
        )
        self.assertEqual(len(requests), 2)
        return result

    def test_wallet_tag_rotation_expiry_and_tamper_do_not_confer_execution_identity(self):
        collect_and_write_deepseek_observation(
            self.obs_path, api_key=TEST_API_KEY, secret=COLLECTOR_SECRET,
            checked_at=datetime.fromtimestamp(self.clock.now, timezone.utc), ttl_seconds=30,
            fetcher=lambda *a, **kw: {"is_available": True,
                                      "balance_infos": [{"currency": "CNY", "total_balance": "42.00"}]})
        def status(key=TEST_API_KEY, offset=0):
            return wallet_query_status(self.obs_path, key=key, secret=COLLECTOR_SECRET,
                                       now=self.clock.now+offset)
        self.assertEqual(status()["balance_cny"], 42)
        self.assertEqual(status("other-key"), {"code": "KEY_CHANGED"})
        self.assertEqual(status(offset=31), {"code": "QUOTA_EXPIRED"})
        self.assertNotIn(TEST_API_KEY, self.obs_path.read_text(encoding="utf8"))
        strict = read_and_validate_pool_snapshot(
            self.obs_path, pool_id="deepseek", collector_secret=COLLECTOR_SECRET, now_ts=self.clock.now,
            expected_account_ref="deepseek:wallet", require_attested_identity=True)
        self.assertFalse(strict["ok"])
        data = json.loads(self.obs_path.read_text(encoding="utf8"))
        data["deepseek"]["balance_cny"] = 1000
        self.obs_path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(status(), {"code": "QUOTA_UNVERIFIED"})
        data["deepseek"].pop("wallet_query_tag")
        update_signed_pool_observation(self.obs_path, "deepseek", data["deepseek"], COLLECTOR_SECRET)
        self.assertEqual(status(), {"code": "REFRESH_REQUIRED"})

    def test_incomplete_http_read_then_success_on_single_retry(self):
        result = self._collect_from_truncated_http_fixture(failed_attempts=1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["row"]["balance_cny"], 19.5)

    def test_two_incomplete_http_reads_replace_positive_balance_and_block_budget_gate(self):
        collect_and_write_deepseek_observation(
            self.obs_path, api_key=TEST_API_KEY, secret=COLLECTOR_SECRET, checked_at=self.clock.dt(),
            fetcher=lambda *_a, **_kw: {"is_available": True, "balance_infos": [
                {"currency": "CNY", "total_balance": "19.50"},
            ]},
        )
        self.assertTrue(self.gate.preflight(assignee="deepseek", estimated_cost=0.05)["allow"])
        self.clock.advance(1)
        result = self._collect_from_truncated_http_fixture(failed_attempts=2)
        self.assertFalse(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertEqual(result["code"], "QUOTA_PROVIDER_UNAVAILABLE")
        self.assertEqual(result["error"], "DeepSeek balance response was incomplete")
        self.assertNotIn("balance_cny", result["row"])
        self.assertNotIn("balances", result["row"])
        stored = self.obs_path.read_text(encoding="utf-8")
        self.assertNotIn(TEST_API_KEY, stored)
        self.assertNotIn("fixture-partial-body", stored)
        row = result["row"]
        self.assertEqual(row["signature"], sign_observation("deepseek", row, COLLECTOR_SECRET))
        snapshot = read_and_validate_pool_snapshot(
            self.obs_path, pool_id="deepseek", collector_secret=COLLECTOR_SECRET,
            now_ts=self.clock.now, expected_account_ref="deepseek:wallet",
        )
        self.assertFalse(snapshot["ok"])
        self.assertEqual(snapshot["code"], "QUOTA_UNKNOWN")
        self.assertIn("collector error", snapshot["detail"])
        decision = self.gate.preflight(assignee="deepseek", estimated_cost=0.05)
        self.assertFalse(decision["allow"])
        self.assertEqual(decision["code"], "QUOTA_UNKNOWN")

    def test_http_collector_preserves_gemini_and_syncs_engine_and_budget_gate(self) -> None:
        # Pre-seed sibling gemini pool observation
        write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=88.0,
            weekly_pct=77.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
        )

        def _ok_handler(req_handler):
            body = json.dumps(
                {
                    "is_available": True,
                    "balance_infos": [
                        {
                            "currency": "CNY",
                            "total_balance": "50.00",
                            "granted_balance": "10.00",
                            "topped_up_balance": "40.00",
                        },
                        {
                            "currency": "USD",
                            "total_balance": "7.25",
                            "granted_balance": "0.00",
                            "topped_up_balance": "7.25",
                        },
                    ],
                }
            ).encode("utf-8")
            req_handler.send_response(200)
            req_handler.send_header("Content-Type", "application/json")
            req_handler.send_header("Content-Length", str(len(body)))
            req_handler.end_headers()
            req_handler.wfile.write(body)

        server, thread, seen = _start_mock_server(_ok_handler)
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        url = f"http://127.0.0.1:{server.server_address[1]}/user/balance"
        res = collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            ttl_seconds=120.0,
            api_url=url,
            checked_at=self.clock.dt(),
        )

        self.assertTrue(res["ok"])
        self.assertTrue(res["persisted"])
        self.assertEqual(res["target_currency"], "CNY")
        self.assertEqual(res["target_total"], "50.00")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["path"], "/user/balance")
        self.assertEqual(seen[0]["authorization"], f"Bearer {TEST_API_KEY}")

        raw_obs = json.loads(self.obs_path.read_text(encoding="utf-8"))
        self.assertIn("gemini", raw_obs)
        self.assertIn("deepseek", raw_obs)
        self.assertEqual(raw_obs["deepseek"]["balance_cny"], 50.0)
        self.assertEqual(raw_obs["deepseek"]["balance_cny_decimal"], "50.00")
        self.assertEqual(raw_obs["deepseek"]["balance_usd"], 7.25)
        self.assertEqual(raw_obs["deepseek"]["balance_usd_decimal"], "7.25")
        self.assertEqual(raw_obs["deepseek"]["balances"]["CNY"]["topped_up_balance"], "40.00")

        # Writing gemini again MUST preserve deepseek
        write_signed_gemini_observations(
            self.obs_path,
            five_hour_pct=85.0,
            weekly_pct=75.0,
            secret=COLLECTOR_SECRET,
            account_ref="antigravity:install-001",
            ttl_seconds=300.0,
            checked_at=self.clock.dt(),
        )
        raw_obs_after = json.loads(self.obs_path.read_text(encoding="utf-8"))
        self.assertIn("deepseek", raw_obs_after)
        self.assertEqual(raw_obs_after["deepseek"]["balance_cny_decimal"], "50.00")

        # V1ControlEngine sync & dispatch work end-to-end
        sync_res = self.engine.sync_pool_from_observations("deepseek")
        self.assertTrue(sync_res["synced"])
        self.assertEqual(sync_res["pool"]["effective_availability"], "AVAILABLE")
        task = self._new_task("Funded DeepSeek dispatch")
        disp = self.engine.dispatch_attempt(
            actor="leader", task_id=task["task_id"], dispatch_id="ds-ok-1", model="deepseek"
        )
        self.assertEqual(disp["outcome"], "ACCEPTED")

        # BudgetGate preflight(assignee="deepseek") works end-to-end
        pref = self.gate.preflight(assignee="deepseek", model="deepseek-v4.1-flash-1017", estimated_cost=0.05)
        self.assertTrue(pref["allow"], pref)

    def test_redirect_302_is_rejected_without_following(self) -> None:
        redirect_hits: list[str] = []

        def _target_handler(req_handler):
            redirect_hits.append(req_handler.headers.get("Authorization") or "")
            req_handler.send_response(200)
            req_handler.end_headers()

        target_srv, target_thr, _ = _start_mock_server(_target_handler)
        self.addCleanup(target_thr.join, 2.0)
        self.addCleanup(target_srv.server_close)
        self.addCleanup(target_srv.shutdown)

        target_url = f"http://127.0.0.1:{target_srv.server_address[1]}/steal"

        def _redir_handler(req_handler):
            req_handler.send_response(302)
            req_handler.send_header("Location", target_url)
            req_handler.end_headers()

        redir_srv, redir_thr, _ = _start_mock_server(_redir_handler)
        self.addCleanup(redir_thr.join, 2.0)
        self.addCleanup(redir_srv.server_close)
        self.addCleanup(redir_srv.shutdown)

        res = collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            api_url=f"http://127.0.0.1:{redir_srv.server_address[1]}/user/balance",
            checked_at=self.clock.dt(),
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["persisted"])
        self.assertIn("HTTPError", res["error"])
        self.assertEqual(redirect_hits, [], "Bearer token must never be forwarded to redirect target")

    def test_is_available_false_and_zero_balance_hard_block_even_with_override(self) -> None:
        t_block = self._new_task("Exhausted deepseek block")
        pre_ov = self.engine.grant_audit_override(
            actor="owner",
            reason="pre-issued while unknown",
            account_ref="deepseek:wallet",
            pool_id="deepseek",
            task_id=t_block["task_id"],
            ttl_seconds=600.0,
        )

        # Case 1: is_available=False with 0.00 balance
        res = collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            checked_at=self.clock.dt(),
            fetcher=lambda *_a, **_kw: {
                "is_available": False,
                "balance_infos": [{"currency": "CNY", "total_balance": "0.00"}],
            },
        )
        self.assertFalse(res["ok"])
        sync_res = self.engine.sync_pool_from_observations("deepseek")
        self.assertTrue(sync_res["synced"])
        self.assertEqual(sync_res["pool"]["effective_availability"], "EXHAUSTED")

        with self.assertRaises(EngineError) as ctx_ov:
            self.engine.grant_audit_override(
                actor="owner",
                reason="cannot override exhausted",
                account_ref="deepseek:wallet",
                pool_id="deepseek",
                task_id=t_block["task_id"],
                ttl_seconds=120.0,
            )
        self.assertEqual(ctx_ov.exception.status, 409)
        self.assertEqual(ctx_ov.exception.code, "OVERRIDE_FORBIDDEN_FOR_STATE")

        with self.assertRaises(EngineError) as ctx_disp:
            self.engine.dispatch_attempt(
                actor="owner",
                task_id=t_block["task_id"],
                dispatch_id="ds-ex-block-1",
                model="deepseek",
                override_id=pre_ov["override_id"],
            )
        self.assertEqual(ctx_disp.exception.status, 409)
        self.assertEqual(ctx_disp.exception.code, "QUOTA_EXHAUSTED")

    def test_low_and_available_thresholds(self) -> None:
        # balance_cny=3.50 (<= 5.0) -> LOW
        collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            checked_at=self.clock.dt(),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "3.50"}],
            },
        )
        low_sync = self.engine.sync_pool_from_observations("deepseek")
        self.assertTrue(low_sync["synced"])
        self.assertEqual(low_sync["pool"]["effective_availability"], "LOW")

        # balance_cny=50.00 (> 5.0) -> AVAILABLE
        collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            checked_at=self.clock.dt(),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "50.00"}],
            },
        )
        ok_sync = self.engine.sync_pool_from_observations("deepseek")
        self.assertTrue(ok_sync["synced"])
        self.assertEqual(ok_sync["pool"]["effective_availability"], "AVAILABLE")

    def test_errors_and_float_money_overwrite_prior_positive_balance_fail_closed(self) -> None:
        # Ensure parse_deepseek_balance_payload rejects float, int, negative, non-finite
        for bad_val in (50.0, 50, "-1.00", "NaN", "Infinity", True, None):
            with self.assertRaises(ValueError):
                parse_deepseek_balance_payload(
                    {
                        "is_available": True,
                        "balance_infos": [{"currency": "CNY", "total_balance": bad_val}],
                    }
                )

        failure_fetchers = [
            lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("request timed out")),
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("HTTP 500 Internal Server Error")),
            lambda *_a, **_kw: "not-a-json-object",
            lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": 12.34}],
            },
        ]

        for idx, bad_fetcher in enumerate(failure_fetchers):
            # First write positive balance
            ok_res = collect_and_write_deepseek_observation(
                self.obs_path,
                api_key=TEST_API_KEY,
                secret=COLLECTOR_SECRET,
                checked_at=self.clock.dt(),
                fetcher=lambda *_a, **_kw: {
                    "is_available": True,
                    "balance_infos": [{"currency": "CNY", "total_balance": "50.00"}],
                },
            )
            self.assertTrue(ok_res["ok"])
            self.assertTrue(self.gate.preflight(assignee="deepseek", estimated_cost=0.05)["allow"])

            # Now simulate failure -> MUST overwrite positive balance with fail-closed error row
            fail_res = collect_and_write_deepseek_observation(
                self.obs_path,
                api_key=TEST_API_KEY,
                secret=COLLECTOR_SECRET,
                checked_at=self.clock.dt(),
                fetcher=bad_fetcher,
            )
            self.assertFalse(fail_res["ok"], f"case {idx}")
            self.assertTrue(fail_res["persisted"])
            self.assertNotIn("balance_cny", fail_res["row"])

            sync_fail = self.engine.sync_pool_from_observations("deepseek")
            self.assertFalse(sync_fail["synced"])
            self.assertEqual(sync_fail["code"], "QUOTA_UNKNOWN")
            self.assertEqual(sync_fail["pool"]["effective_availability"], "UNKNOWN")

            pref_fail = self.gate.preflight(assignee="deepseek", estimated_cost=0.05)
            self.assertFalse(pref_fail["allow"])
            self.assertEqual(pref_fail["code"], "QUOTA_UNKNOWN")

    def test_original_expires_at_non_renewal_and_corrupt_file_protection(self) -> None:
        collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            ttl_seconds=90.0,
            checked_at=self.clock.dt(),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "25.00"}],
            },
        )
        s1 = self.engine.sync_pool_from_observations("deepseek")
        self.assertTrue(s1["synced"])
        orig_exp = s1["pool"]["expires_at"]

        self.clock.advance(45.0)
        s2 = self.engine.sync_pool_from_observations("deepseek")
        self.assertTrue(s2["synced"])
        self.assertAlmostEqual(s2["pool"]["expires_at"], orig_exp, places=3)

        self.clock.advance(50.0)
        s3 = self.engine.sync_pool_from_observations("deepseek")
        self.assertFalse(s3["synced"])
        self.assertEqual(s3["code"], "QUOTA_EXPIRED")
        self.assertEqual(s3["pool"]["effective_availability"], "UNKNOWN")

        # Corrupt observations file must raise ValueError and never silently wipe
        corrupt_path = self.root / "corrupt.json"
        corrupt_path.write_text("{corrupt", encoding="utf-8")
        with self.assertRaises(ValueError):
            update_signed_pool_observation(corrupt_path, "deepseek", {"x": 1}, COLLECTOR_SECRET)
        self.assertEqual(corrupt_path.read_text(encoding="utf-8"), "{corrupt")

    def test_cli_exit_codes_and_secret_file(self) -> None:
        def _clean_env(**overrides: str) -> dict[str, str]:
            env = {k: v for k, v in os.environ.items() if k not in (DEEPSEEK_API_KEY_ENV, "MEOWTEAM_COLLECTOR_SECRET")}
            env.update(overrides)
            return env

        # Missing API key -> exit 2
        with patch.dict(os.environ, _clean_env(), clear=True):
            rc = collect_deepseek_quota.main(["--observations", str(self.obs_path), "--once"])
        self.assertEqual(rc, 2)

        # Missing secret -> exit 2
        with patch.dict(os.environ, _clean_env(**{DEEPSEEK_API_KEY_ENV: TEST_API_KEY}), clear=True):
            rc = collect_deepseek_quota.main(["--observations", str(self.obs_path), "--once"])
        self.assertEqual(rc, 2)

        secret_file = self.root / "collector.secret"
        secret_file.write_text(COLLECTOR_SECRET.decode("utf-8"), encoding="utf-8")

        def _cli_ok(req_handler):
            body = json.dumps(
                {
                    "is_available": True,
                    "balance_infos": [{"currency": "CNY", "total_balance": "19.50"}],
                }
            ).encode("utf-8")
            req_handler.send_response(200)
            req_handler.send_header("Content-Type", "application/json")
            req_handler.send_header("Content-Length", str(len(body)))
            req_handler.end_headers()
            req_handler.wfile.write(body)

        srv, thr, _ = _start_mock_server(_cli_ok)
        self.addCleanup(thr.join, 2.0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with patch.dict(os.environ, _clean_env(**{DEEPSEEK_API_KEY_ENV: TEST_API_KEY}), clear=True):
            rc = collect_deepseek_quota.main(
                [
                    "--observations",
                    str(self.obs_path),
                    "--secret-file",
                    str(secret_file),
                    "--api-url",
                    f"http://127.0.0.1:{srv.server_address[1]}/user/balance",
                    "--once",
                ]
            )
        self.assertEqual(rc, 0)
        qc = read_quota_center(self.obs_path, collector_secret=COLLECTOR_SECRET)
        ds_group = next(g for g in qc["groups"] if g["id"] == "deepseek")
        self.assertEqual(ds_group["status"], "snapshot")
        self.assertEqual(ds_group["metrics"][0]["value"], 19.5)

        # Unavailable / HTTP 500 -> exit 1 and fail-closed observation
        def _cli_err(req_handler):
            req_handler.send_response(500)
            req_handler.end_headers()

        err_srv, err_thr, _ = _start_mock_server(_cli_err)
        self.addCleanup(err_thr.join, 2.0)
        self.addCleanup(err_srv.server_close)
        self.addCleanup(err_srv.shutdown)

        with patch.dict(os.environ, _clean_env(**{DEEPSEEK_API_KEY_ENV: TEST_API_KEY}), clear=True):
            rc_err = collect_deepseek_quota.main(
                [
                    "--observations",
                    str(self.obs_path),
                    "--secret-file",
                    str(secret_file),
                    "--api-url",
                    f"http://127.0.0.1:{err_srv.server_address[1]}/user/balance",
                    "--once",
                ]
            )
        self.assertEqual(rc_err, 1)

    def test_strict_cny_only_isolation_and_usd_only_fail_closed(self) -> None:
        # 1. CLI rejects --currency USD
        with self.assertRaises(SystemExit) as cli_exc:
            collect_deepseek_quota.parse_args(
                ["--observations", str(self.obs_path), "--currency", "USD", "--once"]
            )
        self.assertNotEqual(cli_exc.exception.code, 0)

        # 2. Parser and collector reject target_currency="USD" with ValueError
        with self.assertRaises(ValueError):
            parse_deepseek_balance_payload(
                {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "12.50"}]},
                target_currency="USD",
            )
        with self.assertRaises(ValueError):
            collect_and_write_deepseek_observation(
                self.obs_path,
                api_key=TEST_API_KEY,
                secret=COLLECTOR_SECRET,
                target_currency="USD",
                checked_at=self.clock.dt(),
                fetcher=lambda *_a, **_kw: {
                    "is_available": True,
                    "balance_infos": [{"currency": "USD", "total_balance": "12.50"}],
                },
            )

        # 3. Official /user/balance returning valid USD-only payload -> fail-closed QUOTA_UNKNOWN
        res = collect_and_write_deepseek_observation(
            self.obs_path,
            api_key=TEST_API_KEY,
            secret=COLLECTOR_SECRET,
            checked_at=self.clock.dt(),
            fetcher=lambda *_a, **_kw: {
                "is_available": True,
                "balance_infos": [{"currency": "USD", "total_balance": "12.50"}],
            },
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["persisted"])
        self.assertEqual(res["code"], "QUOTA_CURRENCY_UNSUPPORTED")
        self.assertIn("USD-only", res["error"])
        self.assertEqual(res["row"]["currency"], "CNY")
        self.assertNotIn("balance_cny", res["row"])
        self.assertEqual(res["row"]["balances"]["USD"]["total_balance"], "12.50")

        sync_res = self.engine.sync_pool_from_observations("deepseek")
        self.assertFalse(sync_res["synced"])
        self.assertEqual(sync_res["code"], "QUOTA_UNKNOWN")
        self.assertEqual(sync_res["pool"]["effective_availability"], "UNKNOWN")

        pref = self.gate.preflight(assignee="deepseek", estimated_cost=0.05)
        self.assertFalse(pref["allow"])
        self.assertEqual(pref["code"], "QUOTA_UNKNOWN")

    def test_concurrent_dual_write_threads_preserve_both_pools(self) -> None:
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def _gemini_thread() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(25):
                    write_signed_gemini_observations(
                        self.obs_path,
                        five_hour_pct=max(10.0, 95.0 - i),
                        weekly_pct=80.0,
                        secret=COLLECTOR_SECRET,
                        account_ref="antigravity:thr-001",
                        ttl_seconds=300.0,
                        checked_at=self.clock.dt(),
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def _deepseek_thread() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(25):
                    collect_and_write_deepseek_observation(
                        self.obs_path,
                        api_key=TEST_API_KEY,
                        secret=COLLECTOR_SECRET,
                        account_ref="deepseek:thr-wallet",
                        ttl_seconds=300.0,
                        checked_at=self.clock.dt(),
                        fetcher=lambda *_a, bal=f"{30 + i}.00", **_kw: {
                            "is_available": True,
                            "balance_infos": [{"currency": "CNY", "total_balance": bal}],
                        },
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t_gem = threading.Thread(target=_gemini_thread)
        t_ds = threading.Thread(target=_deepseek_thread)
        t_gem.start()
        t_ds.start()
        t_gem.join(timeout=15.0)
        t_ds.join(timeout=15.0)
        self.assertFalse(t_gem.is_alive())
        self.assertFalse(t_ds.is_alive())
        self.assertEqual(errors, [])

        qc = read_quota_center(self.obs_path, now=self.clock.dt(), collector_secret=COLLECTOR_SECRET)
        by_id = {g["id"]: g for g in qc["groups"]}
        self.assertEqual(by_id["gemini"]["status"], "snapshot")
        self.assertEqual(by_id["deepseek"]["status"], "snapshot")

        v_gem = read_and_validate_pool_snapshot(
            self.obs_path,
            pool_id="gemini",
            collector_secret=COLLECTOR_SECRET,
            now_ts=self.clock.now,
            expected_account_ref="antigravity:thr-001",
        )
        v_ds = read_and_validate_pool_snapshot(
            self.obs_path,
            pool_id="deepseek",
            collector_secret=COLLECTOR_SECRET,
            now_ts=self.clock.now,
            expected_account_ref="deepseek:thr-wallet",
        )
        self.assertTrue(v_gem["ok"], v_gem)
        self.assertTrue(v_ds["ok"], v_ds)

    def test_concurrent_dual_write_processes_preserve_both_pools(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        err_queue = ctx.Queue()
        p_gem = ctx.Process(
            target=_mp_write_gemini_worker,
            args=(str(self.obs_path), COLLECTOR_SECRET, 15, err_queue),
        )
        p_ds = ctx.Process(
            target=_mp_write_deepseek_worker,
            args=(str(self.obs_path), COLLECTOR_SECRET, TEST_API_KEY, 15, err_queue),
        )
        p_gem.start()
        p_ds.start()
        p_gem.join(timeout=20.0)
        p_ds.join(timeout=20.0)
        if p_gem.is_alive():
            p_gem.terminate()
        if p_ds.is_alive():
            p_ds.terminate()

        self.assertEqual(p_gem.exitcode, 0)
        self.assertEqual(p_ds.exitcode, 0)
        errs = []
        while not err_queue.empty():
            errs.append(err_queue.get_nowait())
        self.assertEqual(errs, [])

        now_dt = datetime.now(timezone.utc)
        qc = read_quota_center(self.obs_path, now=now_dt, collector_secret=COLLECTOR_SECRET)
        by_id = {g["id"]: g for g in qc["groups"]}
        self.assertEqual(by_id["gemini"]["status"], "snapshot")
        self.assertEqual(by_id["deepseek"]["status"], "snapshot")

        v_gem = read_and_validate_pool_snapshot(
            self.obs_path,
            pool_id="gemini",
            collector_secret=COLLECTOR_SECRET,
            now_ts=now_dt.timestamp(),
            expected_account_ref="antigravity:mp-001",
        )
        v_ds = read_and_validate_pool_snapshot(
            self.obs_path,
            pool_id="deepseek",
            collector_secret=COLLECTOR_SECRET,
            now_ts=now_dt.timestamp(),
            expected_account_ref="deepseek:mp-wallet",
        )
        self.assertTrue(v_gem["ok"], v_gem)
        self.assertTrue(v_ds["ok"], v_ds)


if __name__ == "__main__":
    unittest.main()
