import json
import threading
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dispatch_core import Board, Conflict
from run_board import NeonBridge, start

class Platform(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"demo.sqlite"
        self.base={"id":"test-1","project":"demo","task":"t1","role":"worker","objective":"synthetic"}
        self.board=Board(self.path)

    def test_restart_recovers_pending_and_reuses_previous_session(self):
        first=self.board.enqueue(self.base)
        reopened=Board(self.path)
        reopened.tick_demo()
        jobs=reopened.state()["jobs"]
        self.assertEqual([x["state"] for x in jobs],["review"])
        again=reopened.enqueue(self.base|{"id":"test-2"})
        self.assertEqual(again["detail"]["session_id"],first["detail"]["session_id"])
        self.assertEqual(again["detail"]["kind"],"reuse")
        self.assertEqual(reopened.enqueue(self.base)["id"],first["id"])
        with self.assertRaises(Conflict):
            reopened.enqueue(self.base|{"objective":"different"})

    def test_concurrent_idempotency(self):
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as p:
            ids=list(p.map(lambda _:self.board.enqueue(self.base)["detail"]["session_id"],range(16)))
        self.assertEqual(len(set(ids)),1)
        self.assertEqual(len(self.board.state()["jobs"]),1)

    def test_role_persists_and_gates_do_not_change(self):
        self.board.set_role("worker","claude-sonnet-5-5","medium")
        reopened=Board(self.path)
        self.assertEqual(reopened.route(self.base)["reason"],"APPROVAL_PENDING")

    def test_alerts_persist_and_do_not_repeat(self):
        m="gemini-4-neon"
        for n in (8,5,85):
            self.board.set_quota(m,n,"Demo fixture")
        state=Board(self.path).state()
        self.assertEqual([a["code"] for a in state["alerts"]],["QUOTA_RECOVERED","QUOTA_LOW"])

    def test_bridge_recovers_uncertain_post_via_exact_remote_marker(self):
        b=Board(Path(self.temp.name)/"live.sqlite",live=True,live_session="fixed")
        b.set_quota("gemini-4-neon",80,"Owner observation")
        req=self.base|{"project":"neon-pilot"}
        self.assertEqual(b.enqueue(req)["detail"]["session_id"],"fixed")
        p=object.__new__(NeonBridge)
        remote={"task_id":"a"*32,"objective":p.marker("test-1")+"synthetic","assignee":"gemini-neon"}
        calls=[]
        def call(path,data=None):
            calls.append((path,data))
            if data is not None:
                raise TimeoutError("upstream accepted but response lost")
            if "limit" in path:
                return {"tasks":[remote]}
            return {"status":"review","report":{"summary":"verified"}}
        p.call=call
        with self.assertRaises(TimeoutError):p.tick(b)
        self.assertEqual(b.state()["jobs"][0]["state"],"sending_unknown")
        p.tick(b);p.tick(b)
        self.assertEqual(b.state()["jobs"][0]["state"],"review")
        self.assertEqual(sum(d is not None for _,d in calls),1)

    def test_html_http_preview_post_and_origin_guard(self):
        app,stop=start(self.board,0)
        t=threading.Thread(target=app.serve_forever,daemon=True);t.start()
        self.addCleanup(lambda:(stop.set(),app.shutdown(),app.server_close(),t.join()))
        origin="http://127.0.0.1:"+str(app.server_address[1])
        with urlopen(origin) as f:
            html=f.read().decode()
            self.assertIn("connect-src 'self'",f.headers["Content-Security-Policy"])
        import re
        nonce=re.search('name="meowai" content="([^"]+)"',html).group(1)
        self.assertGreater(len(nonce),20)
        def post(endpoint,actual_origin=origin):
            req=Request(origin+"/api/"+endpoint,data=json.dumps(self.base).encode(),
                headers={"Content-Type":"application/json","X-MeowAI":nonce,"Origin":actual_origin})
            with urlopen(req,timeout=3) as f:return json.load(f)
        with self.assertRaises(HTTPError) as blocked:
            post("jobs","https://example.invalid")
        self.assertEqual(blocked.exception.code,403)
        self.assertEqual(post("route")["kind"],"new")
        self.assertEqual(post("jobs")["state"],"queued")
        with urlopen(origin+"/api/state") as f:self.assertEqual(len(json.load(f)["jobs"]),1)

if __name__=="__main__":
    unittest.main()
