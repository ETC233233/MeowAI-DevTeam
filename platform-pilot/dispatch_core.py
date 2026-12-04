"""Loopback dispatch platform. Demo and live targets never share a queue."""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import time
from uuid import uuid4
from routing import Model, Quota, Request, Session, preview, quota_alert

MODELS = {
    "deepseek-flash": Model(frozenset({"low"}), True, True),
    "gemini-4-neon": Model(frozenset({"medium"}), True, True),
    "gemini-4-hydrogen": Model(frozenset({"medium"}), True, True),
    "claude-sonnet-5-5": Model(frozenset({"medium"}), True, True, True),
}
DEFAULTS = {"leader": ("deepseek-flash", "low"), "worker": ("gemini-4-neon", "medium"),
            "reviewer": ("gemini-4-hydrogen", "medium")}
LIVE_MODEL = "gemini-4-neon"

class Conflict(ValueError):
    pass

def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def clean(value, maximum=160):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError("INVALID_TEXT")
    return value.strip()

class Board:
    def __init__(self, db: Path, live=False, live_session=None, clock=time):
        self.db, self.live, self.live_session, self.clock = db, live, live_session, clock
        with self.tx() as c:
            for ddl in (
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, val TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS roles (id TEXT PRIMARY KEY, model TEXT NOT NULL, effort TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS quotas (model TEXT PRIMARY KEY, remaining REAL, source TEXT NOT NULL, reset REAL, checked REAL NOT NULL)",
                "CREATE TABLE IF NOT EXISTS alerts (seq INTEGER PRIMARY KEY, model TEXT, code TEXT, created REAL)",
                "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, project TEXT, task TEXT, model TEXT, effort TEXT)",
                "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, detail TEXT NOT NULL, upstream TEXT, result TEXT)",
            ):
                c.execute(ddl)
            mode = "live" if live else "demo"
            c.execute("INSERT OR IGNORE INTO meta VALUES ('mode',?)", (mode,))
            if c.execute("SELECT val FROM meta WHERE key='mode'").fetchone()[0] != mode:
                raise ValueError("DATABASE_MODE_MISMATCH")
            c.executemany("INSERT OR IGNORE INTO roles VALUES (?,?,?)", [(k,*v) for k,v in DEFAULTS.items()])
            if not live:
                c.executemany("INSERT OR IGNORE INTO quotas VALUES (?,?,?,?,?)",
                    [(m, n, "Demo fixture", None, self.clock()) for m,n in zip(MODELS,(70,70,70,70))])

    @contextmanager
    def tx(self):
        c=sqlite3.connect(self.db, timeout=5)
        c.row_factory=sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def _quota(self, row):
        if row is None:
            return None
        expired = ((row["reset"] is not None and row["reset"] <= self.clock()) or
                   (self.live and row["checked"] + 10*60 <= self.clock()))
        return Quota(row["remaining"],row["source"],stale=expired)

    def set_role(self, role, model, effort):
        if not all(isinstance(v,str) for v in (role,model,effort)) or role not in DEFAULTS or model not in MODELS or effort not in MODELS[model].efforts:
            raise ValueError("UNSUPPORTED_ROLE_OR_MODEL")
        with self.tx() as c:
            c.execute("UPDATE roles SET model=?,effort=? WHERE id=?", (model,effort,role))

    def set_quota(self, model, remaining, source, reset=None):
        if not isinstance(model,str) or model not in MODELS:
            raise ValueError("MODEL_UNKNOWN")
        if remaining is not None and (type(remaining) not in (int,float) or not 0 <= remaining <= 100):
            raise ValueError("INVALID_REMAINING")
        if reset is not None and (type(reset) not in (int,float) or not 0 <= reset < 32503680000):
            raise ValueError("INVALID_RESET")
        source=clean(source,100)
        with self.tx() as c:
            before=self._quota(c.execute("SELECT * FROM quotas WHERE model=?",(model,)).fetchone())
            c.execute("INSERT OR REPLACE INTO quotas VALUES (?,?,?,?,?)",(model,remaining,source,reset,self.clock()))
            after=self._quota(c.execute("SELECT * FROM quotas WHERE model=?",(model,)).fetchone())
            alert=quota_alert(before,after)
            if alert:
                c.execute("INSERT INTO alerts(model,code,created) VALUES (?,?,?)",(model,alert,self.clock()))

    def _decision(self, c, data):
        norm = {k: clean(data.get(k)) for k in ("role", "project", "task")}
        if "mode" in data:
            norm["mode"] = data["mode"]
        for opt in ("model", "effort", "session_id"):
            if data.get(opt) is not None:
                norm[opt] = clean(data[opt])
        r = Request(**norm)
        defaults={x["id"]:(x["model"], x["effort"]) for x in c.execute("SELECT * FROM roles")}
        quotas={x["model"]: self._quota(x) for x in c.execute("SELECT * FROM quotas")}
        sessions=[Session(**dict(x)) for x in c.execute("SELECT * FROM sessions")]
        catalog=dict(MODELS)
        if self.live:
            model=r.model or defaults.get(r.role, ("",""))[0]
            if model != LIVE_MODEL or not self.live_session:
                return {"kind":"blocked","reason":"LIVE_ADAPTER_NOT_VERIFIED","model":model}
            # This one preconfigured native conversation is scoped to the pilot project.
            if r.project != "neon-pilot":
                return {"kind":"blocked","reason":"LIVE_PROJECT_NOT_BOUND","model":model}
            if r.mode == "new":
                return {"kind":"blocked","reason":"NATIVE_NEW_NOT_VERIFIED","model":model}
            catalog={LIVE_MODEL:Model(frozenset({"medium"}),False,True)}
            sessions=[Session(self.live_session,r.project,r.task,LIVE_MODEL,"medium")]
        return asdict(preview(r,defaults=defaults,catalog=catalog,quotas=quotas,sessions=tuple(sessions)))

    def route(self,data):
        with self.tx() as c:
            return self._decision(c,data)

    def enqueue(self, data):
        key=clean(data.get("id"),80)
        objective=clean(data.get("objective"),500)
        fingerprint=hashlib.sha256(packed(data).encode()).hexdigest()
        with self.tx() as c:
            old=c.execute("SELECT * FROM jobs WHERE id=?",(key,)).fetchone()
            if old:
                if old["fingerprint"]!=fingerprint:
                    raise Conflict("IDEMPOTENCY_KEY_REUSED")
                return self._job(old)
            d=self._decision(c,data)
            if d["kind"]=="blocked":
                return d
            if d["kind"]=="new":
                sid=uuid4().hex
                c.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",(sid,clean(data["project"]),clean(data["task"]),d["model"],d["effort"]))
                d["session_id"]=sid
            d["objective"]=objective
            c.execute("INSERT INTO jobs VALUES (?,?, 'queued', ?, ?, NULL, NULL)",
                      (key,fingerprint,self.clock(),packed(d)))
            return self._job(c.execute("SELECT * FROM jobs WHERE id=?",(key,)).fetchone())

    @staticmethod
    def _job(row):
        j=dict(row)
        j.pop("fingerprint",None)
        j["detail"]=json.loads(j["detail"])
        return j

    def tick_demo(self):
        if self.live:
            raise RuntimeError("MODE")
        # Entire demo execution is a deterministic transaction, safe to recover after a crash.
        with self.tx() as c:
            row=c.execute("SELECT id FROM jobs WHERE state='queued' ORDER BY created,id LIMIT 1").fetchone()
            if row:
                c.execute("UPDATE jobs SET state='review',result=? WHERE id=?",
                    ("Simulated worker completed the task (no provider call).",row["id"]))

    def next_live(self):
        if not self.live:
            raise RuntimeError("MODE")
        with self.tx() as c:
            row=c.execute("SELECT * FROM jobs WHERE state='queued' AND upstream IS NULL ORDER BY created,id LIMIT 1").fetchone()
            if row:
                # Record intent before any network I/O. Never blindly retry an uncertain POST.
                c.execute("UPDATE jobs SET state='sending_unknown' WHERE id=?",(row["id"],))
                return self._job(row)

    def adopt(self,key,upstream):
        with self.tx() as c:
            c.execute("UPDATE jobs SET state='upstream',upstream=? WHERE id=? AND state='sending_unknown'",(upstream,key))

    def sync(self,key,state,result=None):
        with self.tx() as c:
            mapped = "upstream" if state == "queued" else state
            c.execute("UPDATE jobs SET state=?,result=? WHERE id=? AND upstream IS NOT NULL",(mapped,result,key))

    def active_live_jobs(self):
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM jobs WHERE state='sending_unknown' OR "
                "(upstream IS NOT NULL AND state NOT IN ('review','accepted','failed','rejected','merge_authorized','merge_denied')) "
                "ORDER BY created ASC, id ASC"
            ).fetchall()
            return [self._job(row) for row in rows]

    def state(self):
        with self.tx() as c:
            return {"mode":"live" if self.live else "demo",
                    "roles":[dict(r) for r in c.execute("SELECT * FROM roles ORDER BY id")],
                    "models":{m:sorted(x.efforts) for m,x in MODELS.items()},
                    "quotas":[dict(row,stale=self._quota(row).stale) for row in c.execute("SELECT * FROM quotas")],
                    "jobs":[self._job(r) for r in c.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 20")],
                    "alerts":[dict(r) for r in c.execute("SELECT * FROM alerts ORDER BY seq DESC LIMIT 20")]}
