import json,sqlite3,tempfile,unittest
from pathlib import Path
from contextlib import closing
from meowteam.feedback_relay import FeedbackRelay,opaque_marker

def mk_db(p):
    with closing(sqlite3.connect(p)) as c,c: c.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT,envelope TEXT)")
def add_ev(p,tid,et):
    with closing(sqlite3.connect(p)) as c,c: c.execute("INSERT INTO events(task_id,envelope) VALUES(?,?)",(tid,json.dumps({"type":et,"status":"failed" if et=="run.failed" else "review"})))

class FakePub:
    def __init__(self,fail=0,crash=False): self.remote,self.calls,self.fail,self.crash={},[],fail,crash
    def __call__(self,b,tid,seq):
        self.calls.append((b,tid,seq))
        if self.fail>0: self.fail-=1; raise RuntimeError("offline")
        p,body=opaque_marker(b,tid,seq); cr=p not in self.remote; self.remote[p]=body
        if self.crash: self.crash=False; raise OSError("crash")
        return p,cr

class FeedbackRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.now=1700000000.0; self.clock=lambda:self.now
        self.bdb=Path(self.tmp.name)/"b.db"; mk_db(self.bdb); self.sdb=Path(self.tmp.name)/"r.db"
    def test_default_off_and_sparse_only(self):
        pub=FakePub(); r=FeedbackRelay(self.sdb,{"neon":self.bdb},publisher=pub,clock=self.clock)
        add_ev(self.bdb,"a"*32,"report.submitted"); r.tick(); self.assertEqual(pub.calls,[])
        r.watch("neon","b"*32)
        for et in ("task.assigned","run.claimed","run.evidence"): add_ev(self.bdb,"b"*32,et)
        r.tick(); self.assertEqual(pub.calls,[])
        add_ev(self.bdb,"b"*32,"report.submitted"); r.tick(); r.tick(); self.assertEqual(len(pub.calls),1)
        body=json.loads(next(iter(pub.remote.values())))
        self.assertEqual(set(body.keys()),{"version","id"}); self.assertNotIn("b"*32,json.dumps(body))
    def test_crash_restart_idempotent_and_backoff(self):
        pub=FakePub(crash=True); r=FeedbackRelay(self.sdb,{"neon":self.bdb},publisher=pub,clock=self.clock)
        r.watch("neon","c"*32); add_ev(self.bdb,"c"*32,"decision.requested"); r.tick()
        self.assertEqual(len(pub.remote),1); self.assertEqual(r.status_map("neon")["c"*32],"pending")
        self.now+=5; r2=FeedbackRelay(self.sdb,{"neon":self.bdb},publisher=pub,clock=self.clock)
        r2.tick(); r2.tick(); self.assertEqual(len(pub.remote),1); self.assertEqual(r2.status_map("neon")["c"*32],"sent")
        pub2=FakePub(fail=1); r3=FeedbackRelay(Path(self.tmp.name)/"r2.db",{"neon":self.bdb},publisher=pub2,clock=self.clock)
        r3.watch("neon","d"*32); add_ev(self.bdb,"d"*32,"run.failed")
        r3.tick(); r3.tick(); self.assertEqual(len(pub2.calls),1)
        self.now+=5; r3.tick(); self.assertEqual(len(pub2.calls),2); self.assertEqual(r3.status_map("neon")["d"*32],"sent")

    def test_no_false_failure_for_lease_retry_and_no_unconfigured_bridge(self):
        pub=FakePub(); r=FeedbackRelay(self.sdb,{"neon":self.bdb},publisher=pub,clock=self.clock)
        with self.assertRaises(ValueError): r.watch("other","f"*32)
        r.watch("neon","e"*32)
        with closing(sqlite3.connect(self.bdb)) as c,c:
            c.execute("INSERT INTO events(task_id,envelope) VALUES(?,?)",("e"*32,json.dumps({"type":"run.failed","status":"queued","payload":{"private":"test"}})))
        r.tick()
        self.assertEqual(pub.calls,[])
