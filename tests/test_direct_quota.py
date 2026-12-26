import hashlib
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

from starlette.testclient import TestClient
from meowteam.unified import build_hub
import asyncio
from unittest.mock import patch
from meowteam.direct_quota import DirectReadings, antigravity, codex, harness
from meowteam.subscriptions import usage_hint


class DirectQuotaTests(unittest.TestCase):
    def test_antigravity_both_pools(self):
        doc = {"plan":"Google AI Pro", "windows":[
            {"pool":"gemini", "window":"weekly", "fraction":0.75},
            {"pool":"gemini", "window":"5h", "fraction":0},
            {"pool":"antigravity_claude_gpt", "window":"5h", "fraction":1, "reset":None}]}
        with patch("meowteam.direct_quota.read_native_quota", return_value=doc) as fetch:
            rows = antigravity()
            fetch.assert_called_once_with(display_only=True)
        self.assertEqual([m["value"] for m in rows["gemini"]["metrics"]], [0,75])
        self.assertEqual(rows["antigravity_claude_gpt"]["metrics"][0]["value"],100)
        self.assertEqual(rows["gemini"]["plan"],"Google AI Pro")
        self.assertEqual(usage_hint("gemini", rows["gemini"], datetime.now(timezone.utc))[0], "暂缓")

    def test_direct_codex_dynamic_window(self):
        doc = {"plan":"pro", "windows":[{"windowDurationMins":43200,"usedPercent":10,"resetsAt":1},None]}
        with patch("meowteam.direct_quota.read_codex_quota", return_value=doc):
            row = codex()["work_codex"]
            self.assertEqual(row["plan"],"Pro")
            self.assertEqual(row["metrics"][0]["value"],90)
            self.assertTrue(row["metrics"][0]["historical"])
            doc["plan"]="private"
            self.assertIsNone(codex()["work_codex"]["plan"])
            doc["windows"] *= 2
            with self.assertRaises(ValueError):
                codex()

    def test_harness_balance_only(self):
        with patch.dict("os.environ",LOCALAPPDATA="demo"), patch("meowteam.direct_quota.subprocess.run") as run:
            run.return_value.stdout = b'{"balance":"12.3456789"}'
            amount = harness()["deepseek"]["metrics"]
            self.assertEqual([m["value"] for m in amount], [12.3456789])
            run.return_value.stdout = b'{"balance":"NaN"}'
            with self.assertRaises(ValueError):
                harness()

    def test_pacing(self):
        now = datetime.now(timezone.utc)
        metric = dict(minutes=10080,label="每周",value=50,historical=False,reset=(now+timedelta(days=5)).isoformat())
        data = dict(plan="Plus", metrics=[metric])
        self.assertEqual(usage_hint("work_codex",data,now)[0],"短时攻关")
        metric["value"] = 90
        self.assertEqual(usage_hint("work_codex",data,now)[0],"日常候选")
        metric["historical"] = True
        self.assertEqual(usage_hint("work_codex",data,now)[0],"待核实")

    def test_partial_failure_cache_and_expiry(self):
        calls = []
        def first():
            calls.append(1)
            if len(calls)>1:
                raise TimeoutError()
            return {"gemini":{"metrics":[]}}
        def second():
            raise ValueError("private")
        async def check():
            reader = DirectReadings((first,second))
            a,b = await asyncio.gather(reader.read(), reader.read())
            self.assertEqual(a,b)
            self.assertEqual(list(a),["gemini"])
            self.assertEqual(len(calls),1)
            reader.cache.clear()
            self.assertEqual(await reader.read(),{})
        asyncio.run(check())

    def test_endpoint_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            reader = DirectReadings((lambda: {"work_codex":{"metrics":[], "plan":"Plus"}},))
            app = build_hub((), state_dir=home / "hub", require_default_leader=False, quota_reader=reader,
                            require_attested_quota=True, collector_secret=b"n"*32)
            origin = "http://127.0.0.1:8770"
            otp = "local-test-direct-readings"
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
                self.assertIn("work_codex", res.json()["readings"])
                advice = res.json()["advice"]
                self.assertEqual(advice["models"]["gemini-neon"]["pool"], advice["models"]["gemini-hydrogen"]["pool"])
                self.assertEqual(advice["models"]["claude-sonnet-5.5"]["usage"], "未启用")
                self.assertTrue(advice["models"]["claude-sonnet-5.5"]["owner_approval"])
                self.assertNotIn("groups", res.json())
                self.assertFalse(app.state.gate.preflight(assignee="gpt")["allow"])

    def test_dispatch_rechecks_and_revokes_across_both_gates(self):
        from meowteam.direct_quota import client_ref
        secret = b"a" * 32
        doc = {"identity": "A"*43+"=", "plan": "Google AI Pro", "windows": [
            dict(pool="gemini", window=period, fraction=.8,
                 reset=(datetime.now(timezone.utc)+timedelta(hours=3)).isoformat())
            for period in ("weekly", "5h")]}
        ref = client_ref("antigravity", doc, secret)

        async def verify(home):
            reader = DirectReadings((antigravity,))
            app = build_hub((), state_dir=home, require_default_leader=False, quota_reader=reader,
                            require_attested_quota=True, collector_secret=secret,
                            v1_expected_pool_accounts={"gemini": ref})
            engine, gate = app.state.v1_engine, app.state.gate
            try:
                with patch("meowteam.direct_quota.read_native_quota", return_value=doc) as fetch:
                    view = await reader.read()
                    self.assertNotIn(ref, json.dumps(view))
                    self.assertNotIn(doc["identity"], json.dumps(view))
                    self.assertEqual(engine.get_pool_state("gemini")["effective_availability"], "AVAILABLE")
                    self.assertTrue(gate.preflight(assignee="gemini-neon")["allow"])
                    self.assertEqual(engine.get_pool_state("claude")["effective_availability"], "UNKNOWN")
                    reader.signed["gemini"]["weekly_pct"] = 99
                    self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
                    self.assertEqual(engine.get_pool_state("gemini")["effective_availability"], "UNKNOWN")
                    doc["windows"][0]["fraction"] = 0
                    await engine.refresh_for_dispatch("gemini-neon")
                    self.assertEqual(fetch.call_count, 2)
                    self.assertEqual(engine.get_pool_state("gemini")["effective_availability"], "EXHAUSTED")
                    self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
                    doc["windows"][0]["fraction"] = .9
                    await engine.refresh_for_dispatch("gemini-neon")
                    self.assertTrue(gate.preflight(assignee="gemini-neon")["allow"])
                    from meowteam.quota_center import write_signed_observations
                    write_signed_observations(gate.observations_path, reader.signed, secret)
                    doc["identity"] = "B"*43+"="
                    await engine.refresh_for_dispatch("gemini-neon")
                    self.assertEqual(engine.get_pool_state("gemini")["effective_availability"], "UNKNOWN")
                    self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
                    self.assertIn("gate_note", (await reader.read())["gemini"])
                    doc["identity"] = "A"*43+"="
                    await engine.refresh_for_dispatch("gemini-neon")
                    fetch.side_effect = TimeoutError()
                    await engine.refresh_for_dispatch("gemini-neon")
                    self.assertEqual(await reader.read(), {})
                    self.assertFalse(gate.preflight(assignee="gemini-neon")["allow"])
                    self.assertEqual(engine.get_pool_state("gemini")["effective_availability"], "UNKNOWN")
            finally:
                app.state.desktop_fusion.close()
                engine.close()
                gate.close()
                app.state.org.close()
        with tempfile.TemporaryDirectory() as td:
            asyncio.run(verify(Path(td)/"hub"))

    def test_wallet_and_codex_binding(self):
        from meowteam.direct_quota import native_sample, client_ref
        secret = b"a"*32
        wallet = dict(balance="8.5", identity="C"*43+"=")
        pins = {"deepseek": client_ref("harness", wallet, secret), "work_codex": "codex:test"}
        with patch("meowteam.direct_quota.read_wallet", return_value=wallet):
            view, rows = native_sample(harness, secret, pins)
            self.assertEqual(rows["deepseek"]["balance_cny"], view["deepseek"]["metrics"][0]["value"])
            from meowteam.v1.quota_collector import validate_pool_snapshot_row
            def verdict(now):
                return validate_pool_snapshot_row(pool_id="deepseek", row=rows["deepseek"],
                    collector_secret=secret, now_ts=now, expected_account_ref=pins["deepseek"],
                    require_attested_identity=True)
            self.assertEqual(verdict(time.time())["availability"], "AVAILABLE")
            self.assertEqual(verdict(time.time()+121)["code"], "QUOTA_EXPIRED")
            wallet["identity"] = None
            self.assertFalse(native_sample(harness, secret, pins)[1])
        limits = dict(account_ref="codex:test", account_plan="plus", plan="plus", windows=[
            dict(windowDurationMins=m, usedPercent=5, resetsAt=time.time()+600) for m in [300,10080]])
        with patch("meowteam.direct_quota.read_codex_quota", return_value=limits):
            view, rows = native_sample(codex, secret, pins)
            self.assertEqual(rows["work_codex"]["weekly_pct"], 95)
            self.assertNotIn("codex:test", json.dumps(view))
            limits["windows"][0]["resetsAt"] = 1
            self.assertFalse(native_sample(codex, secret, pins)[1])
            limits["windows"][0]["resetsAt"] = time.time()+600
            limits["account_plan"] = "free"
            self.assertFalse(native_sample(codex, secret, pins)[1])

    def test_http_dispatch_bypasses_dashboard_cache(self):
        secret = b"x"*32
        token = "local-direct-quota-test-" + "a"*32
        origin = "http://127.0.0.1:8770"
        headers = {"Origin": origin, "Authorization": "Bearer "+token, "Idempotency-Key": "fresh-direct-test"}
        def sample(used):
            return dict(account_ref="codex:test", account_plan="plus", plan="plus", windows=[
                dict(windowDurationMins=m, usedPercent=used, resetsAt=time.time()+600) for m in [300,10080]])
        with tempfile.TemporaryDirectory() as td, patch(
                "meowteam.direct_quota.read_codex_quota", side_effect=[sample(10), sample(100)]) as read:
            app = build_hub((), state_dir=Path(td)/"hub", owner_token=token, require_default_leader=False,
                            enable_codex_dispatch=True, quota_reader=DirectReadings((codex,)),
                            require_attested_quota=True, collector_secret=secret,
                            v1_expected_pool_accounts={"work_codex": "codex:test"})
            engine = app.state.v1_engine
            engine.create_task(actor="owner", task_id="local-test", objective="test only")
            with TestClient(app, base_url=origin) as client:
                data = client.get("/api/v1/engine/subscriptions", headers=headers).json()
                self.assertEqual(data["quota_states"]["work_codex"], "AVAILABLE")
                reply = client.post("/api/v1/engine/dispatch", headers=headers, json={
                    "task_id": "local-test", "model": "gpt-6.2-sol", "client_entrypoint": "codex_cli_exec"})
                self.assertEqual(read.call_count, 2)
                self.assertEqual(reply.status_code, 409, reply.text)
                self.assertIn("QUOTA_EXHAUSTED", reply.text)
                self.assertIsNone(engine.get_task("local-test")["active_attempt_id"])

    def test_claude_reset_consensus(self):
        from meowteam.direct_quota import native_sample, client_ref, CLAUDE_TIERS
        from copy import deepcopy
        pool = "antigravity_claude_gpt"
        now = datetime.now(timezone.utc)
        reset = (now + timedelta(hours=4)).isoformat()
        models = [dict(label=name, fraction=1, reset=reset) for name in CLAUDE_TIERS]
        doc = dict(plan="Google AI Pro", identity="A"*43+"=", windows=[
            dict(pool=pool, window="5h", fraction=1, reset=None),
            dict(pool=pool, window="weekly", fraction=.75, reset=(now+timedelta(days=2)).isoformat())],
            details=[dict(models=models), dict(models=deepcopy(models))])
        secret = b"x"*32
        pins = {pool: client_ref("antigravity", doc, secret)}

        def sample(data):
            with patch("meowteam.direct_quota.read_native_quota", return_value=data):
                return native_sample(antigravity, secret, pins)

        view, signed = sample(doc)
        self.assertEqual(view[pool]["metrics"][0]["reset"], reset)
        self.assertIn("GetUserStatus", view[pool]["metrics"][0]["reset_source"])
        self.assertEqual(signed[pool]["five_hour_reset_at"], reset)
        self.assertEqual(signed[pool]["weekly_pct"], 75)
        self.assertIsNone(doc["windows"][0]["reset"])
        for change in (
            lambda d: d["details"][0]["models"].pop(),
            lambda d: d["details"][1]["models"][1].update(fraction=.5),
            lambda d: d["details"][0]["models"][2].update(reset=(now+timedelta(hours=3)).isoformat()),
            lambda d: d["details"][0]["models"][1].update(reset=None),
            lambda d: d["windows"][1].update(reset=None),
            lambda d: d.update(identity="B"*43+"="),
            lambda d: d.update(details=[]),
            lambda d: d["windows"][0].update(fraction=.9),
        ):
            bad = deepcopy(doc)
            change(bad)
            self.assertNotIn(pool, sample(bad)[1])
        for hours in (-1, 6):
            bad = deepcopy(doc)
            for snap in bad["details"]:
                for model in snap["models"]:
                    model["reset"] = (now+timedelta(hours=hours)).isoformat()
            self.assertNotIn(pool, sample(bad)[1])
        primary = (now+timedelta(hours=1)).isoformat()
        doc["windows"][0]["reset"] = primary
        self.assertEqual(sample(doc)[1][pool]["five_hour_reset_at"], primary)
