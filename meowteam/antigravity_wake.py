"""Watch a local MeowAI SQLite queue and wake an Antigravity conversation via agentapi."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from tempfile import mkstemp
from urllib.parse import quote


WAKE_EVENT_TYPES = frozenset({"task.assigned", "execution.verdict", "decision.answered"})


def build_wake_message(task_id: str, role: str) -> str:
    namespace = "meowai-hydrogen_platform" if role == "gemini-hydrogen" else "meowai-team_platform"
    return (
        f"MeowAI 新任务已入队：task_id={task_id}（assignee={role}）。"
        f"请只通过 {namespace} MCP 查询该任务，确认状态为 queued 且分配给 "
        f"{role} 后领取并按验收标准提交报告；若已有报告则只核对不重复提交。"
    )


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    uri = f"file:{quote(resolved.as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.execute("PRAGMA query_only=ON")
    return conn


def load_state(state_path: Path | None, *, db_path: Path, role: str, conversation_id: str) -> dict | None:
    if state_path is None or not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if (
        data.get("db_path") != str(db_path.resolve())
        or data.get("role") != role
        or data.get("conversation_id") != conversation_id
        or not isinstance(data.get("last_seq"), int)
        or not isinstance(data.get("seen_task_ids"), list)
    ):
        return None
    return data


def save_state(state_path: Path | None, *, db_path: Path, role: str, conversation_id: str, last_seq: int, seen_task_ids: set[str]) -> None:
    if state_path is None:
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "db_path": str(db_path.resolve()),
        "role": role,
        "conversation_id": conversation_id,
        "last_seq": last_seq,
        "seen_task_ids": sorted(seen_task_ids),
    }
    fd, tmp_name = mkstemp(prefix=".wake-state-", suffix=".tmp", dir=state_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        tmp_path.replace(state_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def snapshot_baseline(db_path: Path) -> tuple[int, set[str]]:
    conn = connect_readonly(db_path)
    try:
        max_seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        last_seq = int(max_seq_row[0]) if max_seq_row else 0
        task_rows = conn.execute("SELECT id FROM tasks").fetchall()
        seen_task_ids = {str(row[0]) for row in task_rows}
        return last_seq, seen_task_ids
    finally:
        conn.close()


def fetch_new_events(db_path: Path, after_seq: int) -> list[tuple[int, str, str, str, str]]:
    conn = connect_readonly(db_path)
    try:
        rows = conn.execute(
            """
            SELECT e.seq, e.task_id, e.envelope, t.status, t.assignee
            FROM events e
            JOIN tasks t ON t.id = e.task_id
            WHERE e.seq > ?
            ORDER BY e.seq ASC
            """,
            (after_seq,),
        ).fetchall()
        return [(int(seq), str(tid), str(env), str(status), str(assignee)) for seq, tid, env, status, assignee in rows]
    finally:
        conn.close()


def send_wake_via_agentapi(
    *,
    conversation_id: str,
    task_id: str,
    role: str,
    agentapi_bin: str | None = None,
    title: str = "MeowAI Neon Task",
    as_user: bool = False,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    binary = agentapi_bin or shutil.which("agentapi")
    if not binary:
        raise FileNotFoundError("agentapi executable not found in PATH")
    cmd = [binary, "send-message", f"--title={title}"]
    if as_user:
        cmd.append("--as-user")
    cmd.extend([conversation_id, build_wake_message(task_id, role)])
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


class NeonWakeWatcher:
    def __init__(
        self,
        *,
        db_path: Path,
        role: str,
        conversation_id: str,
        state_path: Path | None = None,
        agentapi_bin: str | None = None,
        title: str = "MeowAI Neon Task",
        as_user: bool = False,
        sender=None,
    ) -> None:
        self.db_path = db_path.resolve()
        self.role = role
        self.conversation_id = conversation_id
        self.state_path = state_path.resolve() if state_path else None
        self.agentapi_bin = agentapi_bin
        self.title = title
        self.as_user = as_user
        self.sender = sender or send_wake_via_agentapi
        self.last_seq = 0
        self.seen_task_ids: set[str] = set()
        self._initialized = False

    def initialize(self) -> None:
        saved = load_state(
            self.state_path,
            db_path=self.db_path,
            role=self.role,
            conversation_id=self.conversation_id,
        )
        baseline_seq, baseline_ids = snapshot_baseline(self.db_path)
        if saved is not None:
            # Keep previously seen IDs and never replay tasks that existed before startup.
            self.last_seq = max(int(saved["last_seq"]), baseline_seq)
            self.seen_task_ids = set(saved["seen_task_ids"]) | baseline_ids
        else:
            self.last_seq = baseline_seq
            self.seen_task_ids = baseline_ids
        save_state(
            self.state_path,
            db_path=self.db_path,
            role=self.role,
            conversation_id=self.conversation_id,
            last_seq=self.last_seq,
            seen_task_ids=self.seen_task_ids,
        )
        self._initialized = True

    def poll_once(self) -> list[str]:
        if not self._initialized:
            self.initialize()

        woken: list[str] = []
        rows = fetch_new_events(self.db_path, self.last_seq)
        if not rows:
            return woken

        state_changed = False
        for seq, task_id, raw_envelope, status, assignee in rows:
            try:
                envelope = json.loads(raw_envelope)
            except json.JSONDecodeError:
                self.last_seq = seq
                state_changed = True
                continue

            event_type = envelope.get("type")
            should_wake = (
                assignee == self.role
                and status == "queued"
                and event_type in WAKE_EVENT_TYPES
                and task_id not in self.seen_task_ids
            )
            if should_wake:
                result = self.sender(
                    conversation_id=self.conversation_id,
                    task_id=task_id,
                    role=self.role,
                    agentapi_bin=self.agentapi_bin,
                    title=self.title,
                    as_user=self.as_user,
                )
                if result.returncode != 0:
                    err = (result.stderr or result.stdout or "").strip()
                    print(
                        f"[meowai-wake] send-message failed for task_id={task_id} "
                        f"(rc={result.returncode}): {err}",
                        file=sys.stderr,
                        flush=True,
                    )
                    # Stop advancing cursor so this task can be retried on the next poll.
                    break
                self.seen_task_ids.add(task_id)
                woken.append(task_id)
                print(
                    f"[meowai-wake] woke conversation={self.conversation_id} task_id={task_id}",
                    flush=True,
                )

            self.last_seq = seq
            state_changed = True

        if state_changed:
            save_state(
                self.state_path,
                db_path=self.db_path,
                role=self.role,
                conversation_id=self.conversation_id,
                last_seq=self.last_seq,
                seen_task_ids=self.seen_task_ids,
            )
        return woken


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Watch a local MeowAI SQLite queue and wake an Antigravity conversation via agentapi.",
    )
    parser.add_argument("--db", required=True, type=Path, help="Path to meowteam.sqlite3")
    parser.add_argument("--role", default="gemini-neon", help="Target MeowAI assignee role")
    parser.add_argument("--conversation-id", required=True, help="Target Antigravity conversation ID")
    parser.add_argument("--state-file", type=Path, default=None, help="Optional JSON file for cursor/dedup state")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="Polling interval in seconds")
    parser.add_argument("--agentapi-bin", default=None, help="Optional explicit path to agentapi")
    parser.add_argument("--title", default="MeowAI Neon Task", help="Notification title for agentapi send-message")
    parser.add_argument("--as-user", action="store_true", help="Pass --as-user to agentapi send-message")
    parser.add_argument("--once", action="store_true", help="Initialize and run a single poll cycle then exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    watcher = NeonWakeWatcher(
        db_path=args.db,
        role=args.role,
        conversation_id=args.conversation_id,
        state_path=args.state_file,
        agentapi_bin=args.agentapi_bin,
        title=args.title,
        as_user=args.as_user,
    )

    stop = False

    def handle_signal(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_signal)

    while not stop:
        try:
            watcher.initialize()
            break
        except sqlite3.Error as exc:
            print(f"[meowai-wake] waiting for db ({exc})", file=sys.stderr, flush=True)
            if args.once:
                return 1
            time.sleep(max(args.poll_interval, 0.5))

    print(
        f"[meowai-wake] ready role={watcher.role} conversation={watcher.conversation_id} "
        f"db={watcher.db_path} baseline_seq={watcher.last_seq} baseline_tasks={len(watcher.seen_task_ids)}",
        flush=True,
    )

    if args.once:
        watcher.poll_once()
        return 0

    interval = max(args.poll_interval, 0.2)
    while not stop:
        try:
            watcher.poll_once()
        except Exception as exc:  # noqa: BLE001
            print(f"[meowai-wake] poll error: {exc}", file=sys.stderr, flush=True)
        time.sleep(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
