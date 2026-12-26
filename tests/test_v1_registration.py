"""Registration is atomic even across restarts, concurrent callers and lost HTTP replies."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from meowteam.unified import build_hub
from meowteam.v1 import migrations
from meowteam.v1.engine import EngineError, V1ControlEngine

ORIGIN = "http://127.0.0.1:8770"
TASKS = "/api/v1/engine/tasks"
KEY = "register-durable-0001"
OWNER = "registration-fixture-" + "0" * 32


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.state = Path(td.name) / "hub"
        self.db = self.state / "meowai_v1.sqlite3"

    def engine(self):
        obj = V1ControlEngine(self.db)
        self.addCleanup(obj.close)
        return obj

    def client(self):
        app = build_hub(state_dir=self.state, owner_token=OWNER, local_only=True)
        return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN, "Authorization": "Bearer " + OWNER})

    def test_http_retry_after_restart_returns_current_task_without_overwriting_edits(self):
        headers = {"Idempotency-Key": KEY}
        body = {"objective": "original", "task_kind": "integration", "repo_ref": "repo"}
        with self.client() as client:
            created = client.post(TASKS, headers=headers, json=body)
            self.assertEqual(created.status_code, 201, created.text)
            task = created.json()
            self.assertEqual(task["task_kind"], "integration")
            edited = client.patch(f"{TASKS}/{task['task_id']}", json={"objective":"updated"},
                                  headers={"X-Task-Revision":task["updated_at"]})
            self.assertEqual(edited.status_code, 200)
        with self.client() as client:
            replay = client.post(TASKS, headers=headers, json=body)
            self.assertEqual(replay.status_code, 200)
            self.assertTrue(replay.json()["creation_replayed"])
            self.assertEqual(replay.json()["task_id"], task["task_id"])
            self.assertEqual(replay.json()["objective"], "updated")
            for change in ({"context":"change"}, {"task_kind":"repo_scan"}, {"in_scope_paths":["src"]}):
                conflict = client.post(TASKS, headers=headers, json={**body, **change})
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.json()["code"], "IDEMPOTENCY_CONFLICT")
            result = client.get(f"{TASKS}/{task['task_id']}").json()
            self.assertEqual(len(client.get(TASKS).json()["tasks"]), 1)
            self.assertEqual(sum(e["event_type"] == "task.created" for e in result["events"]), 1)
            self.assertNotIn(KEY, json.dumps(result))

    def test_invalid_header_and_kind_rejected_no_header_still_allows_identical_tasks(self):
        with self.client() as client:
            body = {"objective": "hello"}
            for key in ("", "tiny", "invalid key", "x"*65):
                self.assertEqual(client.post(TASKS, headers={"Idempotency-Key":key}, json=body).status_code, 422)
            self.assertEqual(client.post(TASKS, json={**body, "task_kind":"other"}).status_code, 422)
            ids = [client.post(TASKS, json=body).json()["task_id"] for _ in range(2)]
            self.assertNotEqual(*ids)
            self.assertEqual(len(client.get(TASKS).json()["tasks"]), 2)

    def test_two_engines_claim_one_registration_and_reject_conflicting_changes(self):
        engines = [self.engine(), self.engine()]
        barrier = Barrier(2)

        def register(engine):
            barrier.wait(timeout=10)
            return engine.create_task(actor="owner", objective="same request", idempotency_key=KEY)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(register, engines))
        self.assertEqual(len({r["task_id"] for r in results}), 1)
        self.assertEqual(sum(bool(r.get("creation_replayed")) for r in results), 1)
        with self.assertRaises(EngineError) as conflict:
            engines[0].create_task(actor="owner", objective="different request", idempotency_key=KEY)
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(engines[0].list_tasks()), 1)

    def test_failed_audit_rolls_back_registration_and_key(self):
        engine = self.engine()
        with patch.object(engine, "_append_event", side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError):
                engine.create_task(actor="owner", objective="retry", idempotency_key=KEY)
        self.assertFalse(engine.list_tasks())
        task = engine.create_task(actor="owner", objective="different", idempotency_key=KEY)
        self.assertFalse(task.get("creation_replayed"))

    def test_upgrade_v9_preserves_records_and_refuses_future_schema(self):
        self.state.mkdir()
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:9]):
            self.assertEqual(migrations.apply_migrations(conn), 9)
        with conn:
            conn.execute("INSERT INTO tasks(task_id,objective,context,acceptance_criteria_json,repo_ref,"
                         "base_sha,verify_cmd_id,status,created_at,updated_at) "
                         "VALUES('old','legacy','','[]','','','','OPEN','2026','2026')")
        self.assertEqual(migrations.apply_migrations(conn), migrations.CURRENT_SCHEMA_VERSION)
        self.assertEqual(conn.execute("SELECT task_kind FROM tasks WHERE task_id='old'").fetchone()[0], "")
        with conn:
            conn.execute("INSERT INTO schema_migrations VALUES (999,'future','2026')")
        with self.assertRaisesRegex(RuntimeError, "999"):
            migrations.apply_migrations(conn)
