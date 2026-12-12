import hashlib
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

from starlette.testclient import TestClient
from meowteam.unified import build_hub
from meowteam.widget_quota import read_widgets, windows, wallet


class Widgets(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)
        ms = int(self.now.timestamp()*1000)
        self.w = dict(minutes=43200, remaining=0, resetsAt=None, group="Gemini Models")
        self.doc = dict(ok=True, queryOk=True, windows=[self.w], observedAt=ms, accountKey="private")
        self.day = dict(lastAt=ms, lastUnits=125000000, debitUnits=30000000, creditUnits=100)
        self.book = dict(currency="CNY", lastAt=ms, days={"2026-12-12": self.day})
        self.dsh = dict(accounting=dict(active="hidden", books={"hidden": self.book}))

    def test_group_and_null_reset(self):
        self.doc["windows"].append(dict(self.w, group="Claude and GPT models"))
        r = windows(self.doc, self.now, True)
        self.assertEqual(set(r), {"gemini", "antigravity_claude_gpt"})
        self.assertIsNone(r["gemini"]["metrics"][0]["reset"])
        self.assertEqual(r["gemini"]["metrics"][0]["value"], 0)

    def test_short_windows_first(self):
        self.doc["windows"] = [dict(self.w, minutes=m) for m in (10080, 43200, 300)]
        for gemini, pool in [(True, "gemini"), (False, "work_codex")]:
            rows = windows(self.doc, self.now, gemini)[pool]["metrics"]
            self.assertEqual([r["label"] for r in rows], ["5 小时", "每周", "30 天"])

    def test_dynamic_codex(self):
        metric = windows(self.doc, self.now, False)["work_codex"]["metrics"][0]
        self.assertEqual(metric["label"], "30 天")
        self.assertFalse(metric["historical"])

    def test_stale_and_failed(self):
        for offset, ok in [(120, True), (0, False)]:
            data = windows(dict(self.doc, queryOk=ok), self.now+timedelta(seconds=offset), False)
            self.assertTrue(data["work_codex"]["metrics"][0]["historical"])

    def test_wallet(self):
        self.day["correction"] = dict(amountUnits=20000000, debitUnits=15000000, creditUnits=0)
        r = wallet(self.dsh, self.now)["deepseek"]["metrics"]
        self.assertEqual([x["value"] for x in r], [1.25, 0.35])
        self.assertIn("待核对", r[1]["label"])
        self.assertNotIn("hidden", str(r))

    def test_midnight_and_currency(self):
        self.assertEqual(len(wallet(self.dsh, self.now+timedelta(hours=10))["deepseek"]["metrics"]), 1)
        self.book["currency"] = "USD"
        self.assertEqual(wallet(self.dsh, self.now), {})

    def test_invalid(self):
        for val in [True, -1, 101, float("nan")]:
            self.w["remaining"] = val
            with self.assertRaises(ValueError):
                windows(self.doc, self.now, False)

    def test_endpoint_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            path = home / "AppData/Local/GPTNiangUsage/state/status.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(self.doc))
            bad = home / ".dsh/.dshw-usage.json"
            bad.parent.mkdir()
            bad.write_text("{")
            self.assertEqual(set(read_widgets(home, self.now)), {"work_codex"})
            app = build_hub((), state_dir=home / "hub", require_default_leader=False, widget_home=home,
                            require_attested_quota=True, collector_secret=b"n"*32)
            origin = "http://127.0.0.1:8770"
            otp = "local-test-widget-readings"
            token = home / "hub" / "bootstrap" / (hashlib.sha256(otp.encode()).hexdigest()+".json")
            token.write_text(json.dumps(dict(role="leader", expires_at=time.time()+30)))
            with TestClient(app, base_url=origin) as client:
                url = "/api/hub/quotas"
                self.assertEqual(client.get(url).status_code, 401)
                login = client.post("/api/hub/session/exchange", json={"code":otp}, headers={"Origin":origin})
                self.assertEqual(login.status_code, 200, login.text)
                res = client.get(url)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.headers["Cache-Control"], "no-store")
                self.assertNotIn("private", res.text)
                self.assertIn("work_codex", res.json()["widget_readings"])
                self.assertTrue(all(g["status"] == "unknown" for g in res.json()["groups"]))
                self.assertFalse(app.state.gate.preflight(assignee="gpt")["allow"])
