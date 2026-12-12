from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from meowteam.budget import BudgetGate
from meowteam.quota_center import read_quota_center, write_signed_observations
from meowteam.v1.antigravity_quota import (
    AntigravityQuotaUnavailable, _provider_account_ref, collect_antigravity_observations,
)
from meowteam.v1.quota_collector import (
    collect_and_write_deepseek_observation, fetch_deepseek_balance_http, read_and_validate_pool_snapshot,
)

SECRET = b"quota-fixture-only"
GEMINI = "gemini"
CLAUDE_GPT = "antigravity_claude_gpt"


class CorrectedQuotaSourceTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))) / "quota.json"
        self.now = datetime(2030, 2, 1, tzinfo=timezone.utc)
        self.short = (self.now + timedelta(hours=5)).isoformat()
        self.weekly = (self.now + timedelta(days=7)).isoformat()
        self.payload = {"accountId": "fixture-id", "groups": [
            {"id": "native-gemini", "displayName": "Ignored label", "buckets": [
                {"window": "5h", "applicable": False, "remainingFraction": None},
                {"window": "weekly", "remainingFraction": 0, "resetTime": self.weekly},
            ]},
            {"id": "native-claude", "buckets": [
                {"window": "5h", "remainingFraction": 0, "resetTime": self.short},
                {"window": "weekly", "remainingFraction": 0.8, "resetTime": self.weekly},
            ]},
        ]}
        binding = _provider_account_ref(self.payload, SECRET)
        self.accounts = {GEMINI: binding, CLAUDE_GPT: binding}
        self.ids = {GEMINI: "native-gemini", CLAUDE_GPT: "native-claude"}

    def collect(self, **overrides):
        options = dict(secret=SECRET, expected_accounts=self.accounts, group_ids=self.ids,
                       read=lambda: self.payload, clock=lambda: self.now)
        return collect_antigravity_observations(self.path, **{**options, **overrides})

    def groups(self):
        return {group["id"]: group for group in read_quota_center(
            self.path, now=self.now, collector_secret=SECRET, expected_pool_accounts=self.accounts
        )["groups"]}

    def test_atomically_publishes_verified_groups_without_conflating_zero_and_na(self):
        write_signed_observations(self.path, {"work_codex": {"source": "collector:openai_usage"}}, SECRET)
        self.assertEqual(set(self.collect().values()), {"snapshot"})
        groups = self.groups()
        self.assertEqual(groups[GEMINI]["status"], "snapshot")
        self.assertEqual(groups[GEMINI]["metrics"][0]["state"], "not_applicable")
        self.assertIsNone(groups[GEMINI]["metrics"][0]["value"])
        self.assertEqual(groups[CLAUDE_GPT]["metrics"][0]["value"], 0)
        self.assertEqual(groups[CLAUDE_GPT]["metrics"][0]["reset_at"], self.short)
        stored = self.path.read_text(encoding="utf-8")
        self.assertIn("work_codex", stored)
        self.assertNotIn("fixture-id", stored)
        result = read_and_validate_pool_snapshot(
            self.path, pool_id=GEMINI, collector_secret=SECRET, now_ts=self.now.timestamp(),
            expected_account_ref=self.accounts[GEMINI], require_attested_identity=True,
        )
        self.assertEqual(result["availability"], "EXHAUSTED")
        gate = BudgetGate(self.path.with_name("budget.sqlite3"), self.path, collector_secret=SECRET,
                          expected_pool_accounts=self.accounts, clock=lambda: self.now.timestamp())
        self.addCleanup(gate.close)
        self.assertEqual(gate.preflight(assignee="gemini-neon")["code"], "QUOTA_EXHAUSTED")

    def test_missing_group_is_independent_and_wrong_account_invalidates_old_rows(self):
        self.collect()
        self.payload["groups"].pop()
        self.assertEqual(self.collect()[CLAUDE_GPT], "native_group_missing_or_ambiguous")
        self.assertEqual(self.groups()[GEMINI]["status"], "snapshot")
        self.assertEqual(self.groups()[CLAUDE_GPT]["status"], "unknown")
        self.payload["accountId"] = "fixture-wrong"
        self.assertEqual(set(self.collect().values()), {"account_or_group_binding_mismatch"})
        self.assertEqual(self.groups()[GEMINI]["status"], "unknown")

    def test_native_failure_duplicate_group_and_missing_identity_fail_closed(self):
        self.collect()
        broken_reader = Mock(side_effect=AntigravityQuotaUnavailable("server_missing_or_ambiguous"))
        self.assertEqual(set(self.collect(read=broken_reader).values()), {"server_missing_or_ambiguous"})
        self.assertEqual(self.groups()[GEMINI]["status"], "unknown")
        never = Mock()
        self.assertEqual(set(self.collect(group_ids=dict.fromkeys(self.ids, "duplicate"), read=never).values()),
                         {"duplicate_group_binding"})
        never.assert_not_called()
        self.payload.pop("accountId")
        self.assertEqual(set(self.collect().values()), {"provider_account_not_observed"})

    def test_stale_window_is_never_extended(self):
        self.collect()
        later = self.now + timedelta(seconds=120)
        state = next(g for g in read_quota_center(self.path, now=later, collector_secret=SECRET,
                    expected_pool_accounts=self.accounts)["groups"] if g["id"] == GEMINI)
        self.assertEqual(state["status"], "historical")
        self.assertIsNone(state["metrics"][0].get("state"))

    def test_deepseek_retries_only_transient_failures_and_no_more_than_once(self):
        sample = b'{"is_available":true,"balance_infos":[]}'
        reply = Mock()
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.getcode.return_value = 200
        reply.read.return_value = sample
        url = "https://api.deepseek.com/user/balance"
        for failure in (HTTPError(url, 503, "temporary", None, None), URLError(TimeoutError())):
            with self.subTest(failure=failure), patch("meowteam.v1.quota_collector.build_opener") as mocked, patch(
                    "meowteam.v1.quota_collector.time.sleep") as wait:
                mocked.return_value.open.side_effect = [failure, reply]
                self.assertEqual(fetch_deepseek_balance_http("fixture-key")["is_available"], True)
                self.assertEqual(mocked.return_value.open.call_count, 2)
                wait.assert_called_once_with(0.5)
        with patch("meowteam.v1.quota_collector.build_opener") as mocked, patch(
                "meowteam.v1.quota_collector.time.sleep"):
            mocked.return_value.open.side_effect = HTTPError(url, 503, "fixture", None, None)
            with self.assertRaises(HTTPError):
                fetch_deepseek_balance_http("fixture-key")
            self.assertEqual(mocked.return_value.open.call_count, 2)
        for status in (302, 401, 403, 429):
            with self.subTest(status=status), patch("meowteam.v1.quota_collector.build_opener") as mocked, patch(
                    "meowteam.v1.quota_collector.time.sleep") as wait:
                mocked.return_value.open.side_effect = HTTPError(url, status, "fixture", None, None)
                with self.assertRaises(HTTPError):
                    fetch_deepseek_balance_http("fixture-key")
                mocked.return_value.open.assert_called_once()
                wait.assert_not_called()

    def test_deepseek_errors_do_not_preserve_balance_or_leak_exception_text(self):
        path = self.path
        collect_and_write_deepseek_observation(
            path, api_key="fixture-key", secret=SECRET,
            fetcher=lambda *_a, **_kw: {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "9"}]},
        )
        error = collect_and_write_deepseek_observation(
            path, api_key="fixture-key", secret=SECRET,
            fetcher=Mock(side_effect=TimeoutError("fixture-key")),
        )
        self.assertEqual(error["code"], "QUOTA_TIMEOUT")
        self.assertNotIn("fixture-key", path.read_text(encoding="utf-8"))
        self.assertNotIn("balance_cny", error["row"])
        with patch("meowteam.v1.quota_collector.build_opener") as opener:
            with self.assertRaises(ValueError):
                fetch_deepseek_balance_http("fixture-key", api_url="https://example.invalid/user/balance")
            opener.assert_not_called()
