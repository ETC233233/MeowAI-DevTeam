import json
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from starlette.testclient import TestClient

from meowteam.budget import BudgetGate
from meowteam.protocol import Config, TaskInput, Verdict
from meowteam.quota_center import write_signed_observations
from meowteam.server import build_app
from meowteam.store import Store

TEST_COLLECTOR_SECRET = b"test-only-collector-signing-secret"


SPEC = {
    "objective": "Review demo documentation",
    "context": "Generated demo repository only",
    "acceptance_criteria": ["List requirements", "Describe validation"],
    "assignee": "deepseek",
}
YES = {"approve": True, "reason": "Confirmed for the demo"}


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        now_iso = datetime.now(timezone.utc).isoformat()
        write_signed_observations(self.root / "quota_observations.json", {
            "gemini": {"checked_at": now_iso, "source": "collector:antigravity_usage", "five_hour_pct": 80, "weekly_pct": 80},
            "deepseek": {
                "checked_at": now_iso,
                "source": "collector:deepseek_wallet",
                "currency": "CNY",
                "balance_cny": "50.0",
                "today_cny": "0.0",
                "account_binding": {"api_account_id": "ds-test-acct"},
            },
            "antigravity_claude_gpt": {"checked_at": now_iso, "source": "collector:antigravity_usage", "five_hour_pct": 80, "weekly_pct": 80},
        }, TEST_COLLECTOR_SECRET)
        seed_gate = BudgetGate(
            self.root / "budget.sqlite3",
            self.root / "quota_observations.json",
            collector_secret=TEST_COLLECTOR_SECRET,
        )
        try:
            seed_gate.register_account_binding(
                assignee="deepseek",
                pool="deepseek",
                account_id="ds-test-acct",
                confirmed_by="owner",
                note="Test owner binding",
            )
        finally:
            seed_gate.close()

    def client(self, **options):
        return TestClient(
            build_app(self.root, Config(**options), collector_secret=TEST_COLLECTOR_SECRET),
            base_url="http://127.0.0.1:8765",
        )

    def auth(self, role):
        tokens = json.loads((self.root / "roles.local.json").read_text(encoding="utf-8"))
        return {"Authorization": "Bearer " + tokens[role]}

    def create(self, client, **changes):
        response = client.post("/api/v1/tasks", json={**SPEC, **changes}, headers=self.auth("leader"))
        self.assertEqual(response.status_code, 201, response.text)
        return "/api/v1/tasks/" + response.json()["task_id"]

    def state(self, client, path, expected):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            response = client.get(path, headers=self.auth("leader"))
            self.assertEqual(response.status_code, 200)
            task = response.json()
            if task["status"] == expected:
                return task
            if task["status"] == "failed":
                self.fail(client.get(path + "/events", headers=self.auth("leader")).text)
            time.sleep(0.05)
        self.fail(f"State {expected} not reached: {task}")

    @unittest.skipUnless(shutil.which("git"), "Git is required for the demo worktree")
    def test_mock_worktree_decision_final_review_and_owner_merge_record(self):
        with self.client() as client:
            task_url = self.create(client, operation="demo_worktree", mock_request_decision=True)
            self.state(client, task_url, "pending_owner")
            self.assertFalse((self.root / "worktrees").exists())
            forbidden = client.post(task_url + "/verdict/execution", json=YES,
                                    headers=self.auth("deepseek"))
            self.assertEqual(forbidden.status_code, 403)
            allowed = client.post(task_url + "/verdict/execution", json=YES, headers=self.auth("owner"))
            self.assertEqual(allowed.status_code, 200)
            waiting = self.state(client, task_url, "waiting_leader")
            proof = waiting["run_evidence"][0]
            self.assertEqual(proof["type"], "git.worktree")
            self.assertTrue(proof["clean"] and proof["detached"])
            self.assertEqual((Path(proof["path"]) / "README.md").is_file(), True)
            decision = {"request_id": waiting["pending_decision"]["request_id"], "answer": "QA first"}
            self.assertEqual(client.post(task_url + "/decision", json=decision,
                                         headers=self.auth("deepseek")).status_code, 403)
            self.assertEqual(client.post(task_url + "/decision", json=decision,
                                         headers=self.auth("leader")).status_code, 200)
            self.assertEqual(client.post(task_url + "/decision", json=decision,
                                         headers=self.auth("leader")).status_code, 409)
            review = self.state(client, task_url, "review")
            self.assertEqual(review["attempts"], 2)
            self.assertEqual(review["report"]["findings"][0]["result"], "proposed")
            self.assertEqual(client.post(task_url + "/verdict/merge", json=YES,
                                         headers=self.auth("owner")).status_code, 409)
            self.assertEqual(client.post(task_url + "/verdict/review", json=YES,
                                         headers=self.auth("deepseek")).status_code, 403)
            self.assertEqual(client.post(task_url + "/verdict/review", json=YES,
                                         headers=self.auth("leader")).status_code, 200)
            self.assertEqual(client.post(task_url + "/verdict/merge", json=YES,
                                         headers=self.auth("leader")).status_code, 403)
            self.assertEqual(client.post(task_url + "/verdict/merge", json=YES,
                                         headers=self.auth("owner")).status_code, 200)
            self.state(client, task_url, "merge_authorized")
        with self.client() as client:
            final = self.state(client, task_url, "merge_authorized")
            self.assertEqual(final["merge_authorization"]["actor"], "owner")
            events = client.get(task_url + "/events", headers=self.auth("leader")).json()["events"]
            expected = ["task.assigned", "execution.requested", "execution.verdict", "run.claimed",
                        "run.evidence", "decision.requested", "decision.answered", "run.claimed",
                        "run.evidence", "report.submitted", "review.verdict", "merge.verdict"]
            self.assertEqual([event["type"] for event in events], expected)
            self.assertEqual(events[5]["message_id"], events[6]["correlation_id"])
            self.assertEqual(len({event["message_id"] for event in events}), len(events))
            self.assertEqual(client.get("/api/v1/events?after=" + str(events[-2]["seq"]),
                                        headers=self.auth("leader")).json()["events"], [events[-1]])

    def test_bridge_external_agent_can_request_decision_and_resume(self):
        with self.client(mode="bridge") as client:
            url = self.create(client, assignee="gemini-neon")
            wrong_agent = self.auth("deepseek")
            assigned = self.auth("gemini-neon")
            leader = self.auth("leader")
            claim_url = "/api/v1/agent/claim"
            outcome_url = "/api/v1/agent" + url.removeprefix("/api/v1") + "/outcome"
            self.assertEqual(client.get(url, headers=wrong_agent).status_code, 404)
            self.assertEqual(client.get("/api/v1/events", headers=wrong_agent).json()["events"], [])
            self.assertEqual(client.post(claim_url, headers=wrong_agent).status_code, 204)
            claim = client.post(claim_url, headers=assigned).json()
            self.assertEqual(client.post(claim_url, headers=assigned).status_code, 204)
            ask = {"run_id": claim["run_id"], "outcome": {"kind": "decision_request",
                   "request": {"question": "Which order?", "options": ["A", "B"]}}}
            self.assertEqual(client.post(outcome_url, headers=wrong_agent, json=ask).status_code, 404)
            pending = client.post(outcome_url, headers=assigned, json=ask).json()["pending_decision"]
            decision = {"request_id": pending["request_id"], "answer": "Start with B"}
            self.assertEqual(client.post(url + "/decision", headers=leader, json=decision).status_code, 200)
            resumed = client.post(claim_url, headers=assigned).json()
            self.assertEqual(resumed["task"]["decisions"][0]["answer"], "Start with B")
            self.assertEqual(client.post(outcome_url, headers=assigned, json=ask).status_code, 409)
            report = {"run_id": resumed["run_id"], "outcome": {
                "kind": "report", "summary": "Test report",
                "findings": [{"criterion": item, "result": "unverified", "detail": "Test"}
                             for item in SPEC["acceptance_criteria"]],
            }}
            invalid = {**report, "outcome": {**report["outcome"], "findings": report["outcome"]["findings"][:1]}}
            self.assertEqual(client.post(outcome_url, headers=assigned, json=invalid).status_code, 422)
            self.assertEqual(client.post(outcome_url, headers=assigned, json=report).json()["status"], "review")
            self.assertEqual(client.post(outcome_url, headers=assigned, json=report).status_code, 409)

    def test_limits_rejections_and_role_gates(self):
        with self.client() as client:
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/app.js").status_code, 200)
            self.assertEqual(client.get("/api/v1/tasks").status_code, 401)
            self.assertEqual(client.get("/health", headers={"Host": "evil.example"}).status_code, 403)
            self.assertEqual(client.get("/health", headers={"Origin": "null"}).status_code, 403)
            drafts = [({"risk": "high"}, 403), ({"operation": "publish"}, 422),
                      ({"path": "C:\\MeowLauncher"}, 422), ({"assignee": "claude"}, 403)]
            for fields, code in drafts:
                response = client.post("/api/v1/tasks", headers=self.auth("leader"), json={**SPEC, **fields})
                self.assertEqual(response.status_code, code)
            self.assertEqual(client.post("/api/v1/tasks", headers=self.auth("deepseek"),
                                         json=SPEC).status_code, 403)
            url = self.create(client, assignee="claude", complex_engineering=True)
            self.state(client, url, "pending_owner")
            denied = client.post(url + "/verdict/execution", headers=self.auth("owner"),
                                 json={"approve": False, "reason": "Save Claude budget"})
            self.assertEqual(denied.json()["status"], "rejected")
            self.assertEqual(client.post("/api/v1/agent/claim", headers=self.auth("claude")).status_code, 409)

    def test_concurrent_claim_expiry_and_append_only_events(self):
        gate = BudgetGate(self.root / "budget.sqlite3", self.root / "quota_observations.json", collector_secret=TEST_COLLECTOR_SECRET)
        store = Store(self.root / "test.sqlite3", budget_gate=gate)
        self.addCleanup(store.close)
        task_id = store.create("leader", TaskInput(**SPEC))["task_id"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            attempts = list(pool.map(lambda _: store.claim(None, 0, runner="test"), range(8)))
        self.assertEqual(sum(attempt is not None for attempt in attempts), 1)
        store.expire()
        self.assertEqual(store.get("leader", task_id)["status"], "failed")
        self.assertIsNone(store.claim(None, 1, runner="test"))
        with closing(store.connect()) as db:
            with self.assertRaisesRegex(Exception, "append only"):
                db.execute("DELETE FROM events")

    def test_case_approval_is_single_transition(self):
        store = Store(self.root / "test.sqlite3")
        self.addCleanup(store.close)
        task_id = store.create("leader", TaskInput(**SPEC, risk="medium"))["task_id"]
        def approve(index):
            try:
                return store.verdict("owner", task_id, "execution", Verdict(**YES))["status"]
            except Exception as exc:
                return getattr(exc, "status", None)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertCountEqual(pool.map(approve, range(4)), ["queued", 409, 409, 409])


if __name__ == "__main__":
    unittest.main()
