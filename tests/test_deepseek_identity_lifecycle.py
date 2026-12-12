"""Offline strict-8770 safety cases: a wallet declaration is not Harness identity.

All keys, responses, paths and clocks here belong to disposable fixtures. No
actual Harness login/logout, API credentials, service or account are involved.
"""
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.unified import build_hub

ORIGIN = "http://127.0.0.1:8770"
BASE = "/api/v1/engine/settings/deepseek-quota"
CONFIRM = BASE + "/confirmation"
OWNER = "offline-identity-owner-" + "t" * 32
KEY_A = "sk-fixture-account-a-1111"
KEY_B = "sk-fixture-account-b-2222"


class DeepSeekIdentityLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True)))
        # Never discover a real client, key, service, database or user session.
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TEMP", "TMP", "PATH") if k in os.environ}
        env.update(USERPROFILE=str(self.root), HOME=str(self.root), MEOW_HUB_BUDGET_GATE="1")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch("meowteam.v1.deepseek_adapter.default_dsh_binary", return_value="offline.invalid"))
        self.enterContext(patch("meowteam.v1.deepseek_adapter.default_deepseek_sessions_dir",
                                return_value=self.root / "sessions"))
        self.fetch = self.enterContext(patch("meowteam.v1.hub_routes.fetch_deepseek_balance_http", return_value={
            "is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "10.00"}],
        }))

    @contextmanager
    def strict_hub(self, pinned="deepseek:wallet"):
        app = build_hub(
            (), state_dir=self.root / "hub", owner_token=OWNER, require_default_leader=False,
            collector_secret=b"offline-fixture-identity-only", require_attested_quota=True,
            v1_expected_pool_accounts={"deepseek": pinned}, enable_deepseek_dispatch=True,
        )
        with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN, "Authorization": "Bearer " + OWNER}) as hub:
            yield hub

    def save(self, hub, key=KEY_A):
        saved = hub.post(BASE, json={"api_key": key})
        self.assertEqual(saved.status_code, 200)
        self.assertNotIn(key, saved.text)
        self.assertEqual(hub.get(BASE).json()["wallet_query"]["code"], "CURRENT")

    def challenge(self, hub):
        response = hub.get(CONFIRM)
        self.assertEqual(response.status_code, 200)
        return {"challenge": response.json()["challenge"]}

    def declare(self, hub):
        receipt = hub.post(CONFIRM, json=self.challenge(hub))
        self.assertEqual(receipt.status_code, 200)
        self.assertTrue(receipt.json()["owner_confirmed"])
        self.assertFalse(receipt.json()["execution_verified"])

    def assert_closed(self, hub, dispatch_id):
        state = hub.app.state
        settings = hub.get(BASE).json()
        self.assertIn("ACCOUNT_UNVERIFIED", settings["wake_blockers"])
        self.assertEqual(settings["pool"]["effective_availability"], "UNKNOWN")
        self.assertFalse(state.gate.preflight(assignee="deepseek", estimated_cost=0.05)["allow"])
        task_id = hub.post("/api/v1/engine/tasks", json={"objective": "Offline identity guard"}).json()["task_id"]
        adapter = state.deepseek_adapter
        with (
            patch.object(adapter, "trigger_attempt", side_effect=AssertionError("unexpected launch")) as launch,
            patch.object(state.gate, "reserve", side_effect=AssertionError("unexpected reservation")) as reserve,
        ):
            response = hub.post("/api/v1/engine/dispatch", headers={"Idempotency-Key": dispatch_id},
                                json={"task_id": task_id, "model": "deepseek", "workspace_path": str(self.root)})
            self.assertEqual((response.status_code, response.json()["code"]), (403, "QUOTA_UNKNOWN"))
            launch.assert_not_called()
            reserve.assert_not_called()
        self.assertEqual(state.v1_engine.list_attempts(task_id=task_id), [])
        self.assertIsNone(state.v1_engine.get_task(task_id)["active_attempt_id"])
        self.assertIsNone(adapter.store.get_by_dispatch(dispatch_id=dispatch_id))
        self.assertEqual(state.gate.list_active_reservations(), [])

    def test_declaration_and_equal_balance_cannot_survive_key_rotation_even_back_to_a(self):
        with self.strict_hub() as hub:
            self.save(hub)
            self.declare(hub)
            self.assert_closed(hub, "ds-identity-declared")
            pending = self.challenge(hub)
            for index, key in enumerate((KEY_B, KEY_A)):
                self.save(hub, key)
                self.assertFalse(hub.get(BASE).json()["owner_confirmed"])
                self.assert_closed(hub, f"ds-identity-rotated-{index}")
            self.assertEqual(hub.post(CONFIRM, json=pending).status_code, 409)

    def test_different_pinned_execution_account_cannot_be_repaired_by_owner_declaration(self):
        with self.strict_hub(pinned="fixture-other-execution-account") as hub:
            self.save(hub)
            self.declare(hub)
            self.assert_closed(hub, "ds-other-account")

    def test_challenge_and_wallet_expire_independently_without_renewing_evidence(self):
        with self.strict_hub() as hub:
            self.save(hub)
            engine = hub.app.state.v1_engine
            now = engine._now()
            with patch.object(engine, "_clock", return_value=now) as clock:
                pending = self.challenge(hub)
                clock.return_value = now + 60
                self.assertEqual(hub.post(CONFIRM, json=pending).status_code, 409)
                self.declare(hub)
                pending = self.challenge(hub)
                clock.return_value = hub.get(BASE).json()["wallet_query"]["expires_at"]
                expired = hub.get(BASE).json()
                self.assertEqual(expired["wallet_query"]["code"], "QUOTA_EXPIRED")
                self.assertFalse(expired["owner_confirmed"])
                self.assertEqual(hub.post(CONFIRM, json=pending).status_code, 409)
                self.assert_closed(hub, "ds-wallet-expired")
            self.assertEqual(self.fetch.call_count, 1)

    def test_failed_refresh_and_key_removal_revoke_declaration_and_challenge(self):
        with self.strict_hub() as hub:
            for operation in ("refresh", "remove"):
                self.save(hub)
                self.declare(hub)
                pending = self.challenge(hub)
                if operation == "refresh":
                    self.fetch.side_effect = TimeoutError("fixture")
                    self.assertEqual(hub.post(BASE + "/refresh", json={}).status_code, 200)
                    self.fetch.side_effect = None
                else:
                    self.assertEqual(hub.delete(BASE).status_code, 200)
                settings = hub.get(BASE).json()
                self.assertNotEqual(settings["wallet_query"]["code"], "CURRENT")
                self.assertFalse(settings["owner_confirmed"])
                self.assertEqual(hub.post(CONFIRM, json=pending).status_code, 409)
                self.assert_closed(hub, "ds-lost-" + operation)

    def test_restart_restores_wallet_display_but_not_statement_challenge_or_authority(self):
        with self.strict_hub() as hub:
            self.save(hub)
            self.declare(hub)
            pending = self.challenge(hub)
            wallet = hub.get(BASE).json()["wallet_query"]
        with self.strict_hub() as restarted:
            settings = restarted.get(BASE).json()
            self.assertEqual(settings["wallet_query"], wallet)
            self.assertFalse(settings["owner_confirmed"])
            self.assertEqual(restarted.post(CONFIRM, json=pending).status_code, 409)
            self.assert_closed(restarted, "ds-after-restart")
            self.assertEqual(self.fetch.call_count, 1)
