import json
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .protocol import AGENTS, Ask, Decision, Outcome, TaskInput, Verdict


class Problem(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def require_role(actual, expected):
    if actual != expected:
        raise Problem(403, f"此操作仅由 {expected} 执行")


class Store:
    def __init__(self, path: Path):
        self.path = path
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS tasks(
                    id TEXT PRIMARY KEY, status TEXT NOT NULL, assignee TEXT NOT NULL,
                    created TEXT NOT NULL, data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS task_queue ON tasks(status, created, id);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    envelope TEXT NOT NULL, FOREIGN KEY(task_id) REFERENCES tasks(id)
                );
                CREATE INDEX IF NOT EXISTS task_events ON events(task_id, seq);
                CREATE TRIGGER IF NOT EXISTS immutable_event_update
                    BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'append only'); END;
                CREATE TRIGGER IF NOT EXISTS immutable_event_delete
                    BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'append only'); END;
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def load(db, task_id):
        row = db.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise Problem(404, "任务不存在")
        return json.loads(row[0])

    @staticmethod
    def visible(task, actor):
        if actor in AGENTS and task["assignee"] != actor:
            raise Problem(404, "任务不存在")

    @staticmethod
    def public(task):
        return {key: value for key, value in task.items() if key != "_lease"}

    @staticmethod
    def save(db, task):
        task["updated_at"] = now()
        db.execute(
            "UPDATE tasks SET status=?, data=? WHERE id=?",
            (task["status"], encode(task), task["task_id"]),
        )

    @staticmethod
    def event(db, task, sender, recipient, kind, payload, correlation_id=None):
        envelope = {
            "protocol_version": "1", "message_id": uuid4().hex,
            "task_id": task["task_id"], "timestamp": now(), "sender": sender,
            "recipient": recipient, "type": kind, "status": task["status"],
            "correlation_id": correlation_id, "payload": payload,
        }
        db.execute("INSERT INTO events(task_id,envelope) VALUES (?,?)",
                   (task["task_id"], encode(envelope)))
        return envelope["message_id"]

    def create(self, actor, spec: TaskInput):
        require_role(actor, "leader")
        if spec.risk == "high":
            raise Problem(403, "策略禁止执行高风险任务")
        if spec.assignee == "claude" and not spec.complex_engineering:
            raise Problem(403, "Claude 仅用于标记为复杂开发或重构的任务")
        requires_owner = (spec.risk == "medium" or spec.operation == "demo_worktree"
                          or spec.assignee == "claude")
        task_id = uuid4().hex
        task = {
            **spec.model_dump(mode="json"), "task_id": task_id,
            "status": "pending_owner" if requires_owner else "queued",
            "approvals_required": {
                "execution_owner": requires_owner, "final_leader": True, "merge_owner": True,
            },
            "created_at": now(), "updated_at": now(), "execution_approval": None,
            "pending_decision": None, "decisions": [], "report": None, "run_evidence": [],
            "leader_review": None, "merge_authorization": None, "attempts": 0, "_lease": None,
        }
        with self.write() as db:
            db.execute("INSERT INTO tasks VALUES (?,?,?,?,?)",
                       (task_id, task["status"], spec.assignee, task["created_at"], encode(task)))
            self.event(db, task, actor, spec.assignee, "task.assigned", spec.model_dump())
            if requires_owner:
                self.event(db, task, "system", "owner", "execution.requested",
                           {"risk": spec.risk, "operation": spec.operation})
        return self.public(task)

    def list(self, actor, limit, before):
        query = "SELECT data FROM tasks WHERE rowid < ?"
        params = [before]
        if actor in AGENTS:
            query += " AND assignee=?"
            params.append(actor)
        with closing(self.connect()) as db:
            rows = db.execute(query.replace("SELECT data", "SELECT rowid,data")
                              + " ORDER BY rowid DESC LIMIT ?", [*params, limit + 1]).fetchall()
        return {
            "tasks": [self.public(json.loads(row[1])) for row in rows[:limit]],
            "next_before": rows[limit - 1][0] if len(rows) > limit else None,
        }

    def get(self, actor, task_id):
        with closing(self.connect()) as db:
            task = self.load(db, task_id)
        self.visible(task, actor)
        return self.public(task)

    def events(self, actor, after, limit, task_id=None):
        query = """SELECT seq,envelope FROM events
                   JOIN tasks ON tasks.id=events.task_id WHERE seq>?"""
        params = [after]
        with closing(self.connect()) as db:
            if task_id is not None:
                self.visible(self.load(db, task_id), actor)
                query += " AND task_id=?"
                params.append(task_id)
            if actor in AGENTS:
                query += " AND assignee=?"
                params.append(actor)
            rows = db.execute(query + " ORDER BY seq LIMIT ?", [*params, limit]).fetchall()
        return {"events": [{"seq": seq, **json.loads(body)} for seq, body in rows],
                "next_after": rows[-1][0] if rows else after}

    def verdict(self, actor, task_id, stage, verdict: Verdict):
        rules = {
            "execution": ("owner", "pending_owner", "execution_approval", "queued", "rejected"),
            "review": ("leader", "review", "leader_review", "accepted", "rejected"),
            "merge": ("owner", "accepted", "merge_authorization", "merge_authorized", "merge_denied"),
        }
        role, expected, field, approved, rejected = rules[stage]
        require_role(actor, role)
        with self.write() as db:
            task = self.load(db, task_id)
            if task["status"] != expected:
                raise Problem(409, f"此操作需要状态 {expected}")
            task[field] = {**verdict.model_dump(), "actor": actor, "at": now()}
            task["status"] = approved if verdict.approve else rejected
            self.save(db, task)
            recipient = "owner" if stage == "review" else (
                task["assignee"] if stage == "execution" else "leader"
            )
            self.event(db, task, actor, recipient, f"{stage}.verdict", task[field])
        return self.public(task)

    def decide(self, actor, task_id, decision: Decision):
        require_role(actor, "leader")
        with self.write() as db:
            task = self.load(db, task_id)
            pending = task["pending_decision"]
            if task["status"] != "waiting_leader" or pending["request_id"] != decision.request_id:
                raise Problem(409, "该决策请求已处理或与当前请求不匹配")
            record = {**pending, "answer": decision.answer, "answered_at": now()}
            task["decisions"].append(record)
            task["pending_decision"] = None
            task["status"] = "queued"
            self.save(db, task)
            self.event(db, task, actor, task["assignee"], "decision.answered",
                       {"answer": decision.answer}, decision.request_id)
        return self.public(task)

    def claim(self, actor, lease_seconds, *, runner, task_id=None):
        if task_id is not None and actor not in AGENTS:
            raise Problem(403, "此操作仅由被分配的 Agent 执行")
        with self.write() as db:
            query = "SELECT data FROM tasks WHERE status='queued'"
            params = []
            if actor is not None:
                query += " AND assignee=?"
                params.append(actor)
            if task_id is not None:
                query += " AND id=?"
                params.append(task_id)
            row = db.execute(query + " ORDER BY rowid LIMIT 1", params).fetchone()
            if row is None:
                return None
            task = json.loads(row[0])
            run_id = uuid4().hex
            task["_lease"] = {"run_id": run_id, "expires": time.time() + lease_seconds}
            task["attempts"] += 1
            task["status"] = "running"
            self.save(db, task)
            self.event(db, task, "system", task["assignee"], "run.claimed",
                       {"run_id": run_id, "runner": runner, "lease_seconds": lease_seconds})
        return self.public(task), run_id

    def active_run(self, db, task_id, actor, run_id):
        task = self.load(db, task_id)
        self.visible(task, actor)
        lease = task["_lease"]
        if (task["status"] != "running" or not lease or lease["run_id"] != run_id
                or lease["expires"] <= time.time()):
            raise Problem(409, "执行租约已结束或与当前执行不匹配")
        return task

    def evidence(self, task_id, actor, run_id, proof):
        with self.write() as db:
            task = self.active_run(db, task_id, actor, run_id)
            task["run_evidence"].append({"run_id": run_id, "source": "scheduler", **proof})
            self.save(db, task)
            self.event(db, task, "system", actor, "run.evidence", proof, run_id)
        return self.public(task)

    def complete(self, task_id, actor, run_id, outcome: Outcome):
        with self.write() as db:
            task = self.active_run(db, task_id, actor, run_id)
            task["_lease"] = None
            if isinstance(outcome, Ask):
                if len(task["decisions"]) >= 8:
                    raise Problem(409, "此任务已达到决策往返上限")
                task["status"] = "waiting_leader"
                payload = outcome.request.model_dump()
                request_id = self.event(db, task, actor, "leader", "decision.requested", payload, run_id)
                task["pending_decision"] = {"request_id": request_id, **payload}
            else:
                if [item.criterion for item in outcome.findings] != task["acceptance_criteria"]:
                    raise Problem(422, "报告需按顺序覆盖原始验收标准")
                task["status"] = "review"
                task["report"] = outcome.model_dump()
                self.event(db, task, actor, "leader", "report.submitted", task["report"], run_id)
            self.save(db, task)
        return self.public(task)

    def fail(self, task_id, actor, run_id, reason):
        with self.write() as db:
            task = self.active_run(db, task_id, actor, run_id)
            self.mark_failed(db, task, reason)

    def mark_failed(self, db, task, reason):
        run_id = task["_lease"]["run_id"]
        task["_lease"] = None
        task["status"] = "failed"
        self.save(db, task)
        self.event(db, task, "system", "leader", "run.failed", {"reason": reason}, run_id)

    def expire(self):
        with self.write() as db:
            rows = db.execute("SELECT data FROM tasks WHERE status='running'").fetchall()
            for row in rows:
                task = json.loads(row[0])
                if task["_lease"]["expires"] <= time.time():
                    self.mark_failed(db, task, "lease_expired")
