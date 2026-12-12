"""MeowAI Live Model Cockpit (Phase 2A — Security & Data-Minimization Hardened).

Guarantees:
1. Hard server-side PAUSED enforcement: PAUSED models (e.g. Claude this week) cannot create
   sessions, send messages, or be woken by any request field. Selected historical sessions
   remain read-only viewable.
2. Scoped MCP credentials + two-phase lease/ack delivery: every MCP token is cryptographically
   bound to (client_app, model_id, session_id). Polling leases messages (`LEASED` with lease_id
   and expiry); only explicit `ack` transitions to `DELIVERED`. Disconnected clients can safely
   re-fetch un-acked messages by original `message_id` (or after lease expiry).
3. Data minimization: zero auto-scanning of arbitrary local brain directories; mirrors ONLY
   Owner-explicitly-selected sessions. Raw model `thinking` is NEVER read, stored, or returned.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import time
from typing import Any, Protocol
from uuid import uuid4

from .engine import EngineError, V1ControlEngine
from .neon_bridge import RealAgentApiClient

COCKPIT_HEARTBEAT_TTL_SECONDS = 120.0

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{3,128}$")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_SECRET_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._~+/=-]{8,}|X-Session-Token:\s*\S+|s1\d{2}-[a-z]+-[0-9a-f]{12,}|mcp-[a-z0-9_-]{16,})", re.I)

DELIVERY_STATUS_LABELS: dict[str, str] = {
    "QUEUED": "已写入本地（待对方领取）",
    "LEASED": "已发往目标会话（待对方确认）",
    "SENT": "已发往目标会话（无对方回执）",
    "DELIVERED": "对方已确认",
    "MIRRORED": "本地会话镜像",
    "FAILED": "发送失败",
}


def delivery_status_label(status: str) -> str:
    return DELIVERY_STATUS_LABELS.get(str(status or ""), str(status or ""))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _redact(text: str, limit: int = 8000) -> str:
    cleaned = _SECRET_RE.sub("[REDACTED]", text or "")
    if len(cleaned) > limit:
        return cleaned[:limit] + "\n…（已截断展示）"
    return cleaned


def _extract_visible_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = _USER_REQ_RE.search(raw)
    if m:
        return _redact(m.group(1).strip(), 4000)
    stripped = raw.lstrip()
    if stripped.startswith("<CONTEXT_SUMMARY>") or stripped.startswith("<SYSTEM_MESSAGE>"):
        return ""
    return _redact(raw.strip(), 4000)


def default_antigravity_brain_dir() -> Path:
    env = os.environ.get("MEOW_AGY_BRAIN_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "antigravity" / "brain"


def default_codex_sessions_dir() -> Path:
    env = os.environ.get("MEOW_CODEX_SESSIONS_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".codex" / "sessions"


def default_deepseek_sessions_dir() -> Path:
    env = os.environ.get("MEOW_DEEPSEEK_SESSIONS_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".dsh" / "sessions"


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _ms_to_iso(ms: Any) -> str:
    try:
        val = float(ms)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    # Heuristic: DeepSeek emits epoch milliseconds (~1.7e12); tolerate seconds too
    sec = val / 1000.0 if val > 1e11 else val
    return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat(timespec="milliseconds")


_MISSING_ZSTD_NOTICE = "缺少解压支持：当前 Python 环境缺少 zstd 解压器（需要 Python 3.14+ 内置 compression.zstd 或安装可选依赖 zstandard）。"


def zstd_decompression_available() -> bool:
    """Return True if either Python 3.14+ `compression.zstd` or optional `zstandard` is importable."""
    try:
        import compression.zstd  # noqa: F401

        return True
    except ImportError:
        try:
            import zstandard  # noqa: F401

            return True
        except ImportError:
            return False


def _decompress_complete_zstd_frames(buf: bytes) -> tuple[list[tuple[bytes, int]], int]:
    """Incrementally decompress ONLY complete zstd frames from `buf`.

    - Stops cleanly before any trailing partial/truncated frame without raising or corrupting output.
    - Uses a bounded sliding slice window per frame to stay O(N) on multi-megabyte multi-frame logs.
    Returns `(list_of_(decompressed_bytes, end_offset_in_buf), total_bytes_consumed)`.
    """
    if not buf:
        return [], 0
    zstd_mod = None
    zstd_err: tuple[type[BaseException], ...] = ()
    try:
        import compression.zstd as _czstd  # Python 3.14+ stdlib

        zstd_mod = _czstd
        zstd_err = (_czstd.ZstdError,)
    except ImportError:
        try:
            import zstandard as _zstandard  # Optional fallback on Python <= 3.13

            zstd_mod = _zstandard
            zstd_err = (_zstandard.ZstdError,)
        except ImportError:
            return [], 0

    mv = memoryview(buf)
    pos = 0
    n = len(mv)
    frames: list[tuple[bytes, int]] = []

    while pos < n:
        if hasattr(zstd_mod, "ZstdDecompressor"):
            decomp = zstd_mod.ZstdDecompressor()
            # Python stdlib compression.zstd exposes `.decompress()` + `.eof` + `.unused_data`
            if hasattr(decomp, "eof"):
                win = 32768
                cur = pos
                parts: list[bytes] = []
                eof = False
                consumed = 0
                try:
                    while cur < n:
                        end = min(n, cur + win)
                        out = decomp.decompress(mv[cur:end])
                        if out:
                            parts.append(out)
                        if decomp.eof:
                            consumed = (end - pos) - len(decomp.unused_data)
                            eof = True
                            break
                        cur = end
                        win = min(win * 2, 1024 * 1024)
                except zstd_err:
                    break
                if not eof or consumed <= 0:
                    break
                pos += consumed
                frames.append((b"".join(parts), pos))
                continue
            # Fallback for `zstandard` third-party library on Python 3.11-3.13
            if hasattr(decomp, "decompressobj"):
                obj = decomp.decompressobj()
                win = 32768
                cur = pos
                parts = []
                eof = False
                consumed = 0
                try:
                    while cur < n:
                        end = min(n, cur + win)
                        out = obj.decompress(bytes(mv[cur:end]))
                        if out:
                            parts.append(out)
                        if getattr(obj, "eof", False):
                            unused = getattr(obj, "unused_data", b"")
                            consumed = (end - pos) - len(unused)
                            eof = True
                            break
                        cur = end
                        win = min(win * 2, 1024 * 1024)
                except zstd_err:
                    break
                if not eof or consumed <= 0:
                    break
                pos += consumed
                frames.append((b"".join(parts), pos))
                continue
        break
    return frames, pos


class CursorStoreProtocol(Protocol):
    def load(self, session_key: str) -> dict[str, Any] | None: ...
    def save(self, session_key: str, data: dict[str, Any]) -> None: ...


class _SQLiteReaderCursorStore:
    """Persists confirmed reader offsets & filtered visible cache in `cockpit_reader_cursors`."""

    def __init__(self, engine: V1ControlEngine) -> None:
        self.engine = engine

    def load(self, session_key: str) -> dict[str, Any] | None:
        with self.engine._lock:
            row = self.engine._conn.execute(
                "SELECT * FROM cockpit_reader_cursors WHERE session_key=?",
                (session_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            state = json.loads(row["state_json"] or "{}")
        except json.JSONDecodeError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        state.update(
            {
                "file_path": str(row["file_path"] or ""),
                "file_ino": str(row["file_ino"] or ""),
                "prefix_len": int(row["prefix_len"] or 0),
                "prefix_sha256": str(row["prefix_sha256"] or ""),
                "byte_offset": int(row["byte_offset"] or 0),
            }
        )
        return state

    def save(self, session_key: str, data: dict[str, Any]) -> None:
        client_app = str(data.get("client_app") or "deepseek_harness")
        session_ref = str(data.get("session_ref") or session_key)
        file_path = str(data.get("file_path") or "")
        file_ino = str(data.get("file_ino") or "")
        prefix_len = int(data.get("prefix_len") or 0)
        prefix_sha256 = str(data.get("prefix_sha256") or "")
        byte_offset = int(data.get("safe_byte_offset", data.get("byte_offset") or 0))
        # STRICT SECURITY BOUNDARY: NEVER persist unparsed cross-frame fragments (`pending_line`/`pending_bytes`)!
        persisted_state = {
            "seen_keys": list(data.get("seen_keys") or [])[-4000:],
            "seen_tool_calls": dict(data.get("seen_tool_calls") or {}),
            "messages": list(data.get("messages") or [])[-160:],
            "meta": dict(data.get("meta") or {}),
        }
        now_iso = _utc_now_iso()
        with self.engine._lock:
            self.engine._conn.execute(
                """
                INSERT INTO cockpit_reader_cursors(
                    session_key, client_app, session_ref, file_path, file_ino,
                    prefix_len, prefix_sha256, byte_offset, state_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    file_path=excluded.file_path,
                    file_ino=excluded.file_ino,
                    prefix_len=excluded.prefix_len,
                    prefix_sha256=excluded.prefix_sha256,
                    byte_offset=excluded.byte_offset,
                    state_json=excluded.state_json,
                    updated_at=excluded.updated_at
                """,
                (
                    session_key,
                    client_app,
                    session_ref,
                    file_path,
                    file_ino,
                    prefix_len,
                    prefix_sha256,
                    byte_offset,
                    json.dumps(persisted_state, ensure_ascii=False),
                    now_iso,
                ),
            )
            self.engine._conn.commit()


class DeepSeekZstdTranscriptReader:
    """Strictly read-only incremental multi-frame zstd reader for ONE Owner-selected DeepSeek Harness session.

    Guarantees:
    1. Partial-frame append: consumes ONLY complete zstd frames; trailing incomplete bytes remain pending
       until the rest of the frame arrives.
    2. Reconnect resume & truncation/rotation detection: tracks confirmed `(byte_offset, prefix_sha256, file_ino)`
       and persists via optional `cursor_store`; detects truncated or rotated/replaced logs and resets cleanly.
    3. Deterministic event deduplication: repeated refreshes, reconnects, re-read frames, or overlapping
       `assistant/message` `tool-call` + standalone `tool/call` events emit each visible event exactly once.
    4. Strict zero-raw-reasoning boundary: NEVER reads, stores, or exposes `reasoning`/`thinking`/`thought`
       blocks or raw `data.stream` deltas.
    """

    source_label = "DeepSeek 本地会话日志（只读）"
    missing_zstd_source_label = "DeepSeek 本地会话日志（缺少解压支持）"
    _PREFIX_MAX = 256
    _MAX_SEEN_KEYS = 4000
    _MAX_MESSAGES = 160

    def __init__(
        self,
        sessions_dir: Path | str | None = None,
        *,
        active_window_seconds: float = 45.0,
        cursor_store: CursorStoreProtocol | None = None,
        zstd_available: bool | None = None,
    ) -> None:
        self.sessions_dir = Path(sessions_dir) if sessions_dir is not None else default_deepseek_sessions_dir()
        self.active_window_seconds = float(active_window_seconds)
        self.cursor_store: CursorStoreProtocol | None = cursor_store
        self._zstd_available_override = zstd_available
        self._cursors: dict[str, dict[str, Any]] = {}
        # Cross-frame raw byte fragments stay strictly in RAM (NEVER persisted to SQLite!)
        self._pending_bytes: dict[str, bytes] = {}

    def is_decompression_available(self) -> bool:
        if self._zstd_available_override is not None:
            return bool(self._zstd_available_override)
        return zstd_decompression_available()

    def attach_cursor_store(self, store: CursorStoreProtocol) -> None:
        if self.cursor_store is None:
            self.cursor_store = store

    def _safe_session_path(self, session_ref: str) -> Path | None:
        ref = (session_ref or "").strip()
        if not _SAFE_ID.fullmatch(ref) or ref in (".", ".."):
            return None
        if not self.sessions_dir.is_dir():
            return None
        root = self.sessions_dir.resolve()
        cands = {ref} if ref.startswith("session-") else {ref, f"session-{ref}"}
        matches: list[Path] = []
        try:
            # Direct child: <root>/<cand>/session.v4.jsonl.zstd
            for cname in cands:
                p = (root / cname / "session.v4.jsonl.zstd").resolve()
                if root in p.parents and p.is_file():
                    matches.append(p)
            # Workspace-scoped child: <root>/<workspace-slug>/<cand>/session.v4.jsonl.zstd
            for ws_dir in root.iterdir():
                if not ws_dir.is_dir():
                    continue
                for cname in cands:
                    p = (ws_dir / cname / "session.v4.jsonl.zstd").resolve()
                    if root in p.parents and p.is_file():
                        matches.append(p)
        except OSError:
            return None
        if not matches:
            return None
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0]

    def exists(self, session_ref: str) -> bool:
        return self._safe_session_path(session_ref) is not None

    @staticmethod
    def _fresh_cursor(session_ref: str, *, resets_count: int = 0, last_reset_reason: str = "") -> dict[str, Any]:
        return {
            "client_app": "deepseek_harness",
            "session_ref": session_ref,
            "file_path": "",
            "file_ino": "",
            "prefix_len": 0,
            "prefix_sha256": "",
            "byte_offset": 0,
            "safe_byte_offset": 0,
            "seen_keys": [],
            "seen_tool_calls": {},
            "messages": [],
            "meta": {
                "title": "",
                "observed_model": None,
                "input_tokens": 0,
                "output_tokens": 0,
                "turn_count": 0,
                "open_turn": False,
                "last_event_ts": "",
                "last_preview": "",
                "frames_read": 0,
                "duplicates_skipped": 0,
                "resets_count": resets_count,
                "last_reset_reason": last_reset_reason,
                "partial_tail_bytes": 0,
            },
        }

    def _load_cursor(self, session_ref: str) -> dict[str, Any]:
        if session_ref in self._cursors:
            return self._cursors[session_ref]
        key = f"deepseek_harness:{session_ref}"
        loaded = self.cursor_store.load(key) if self.cursor_store is not None else None
        if isinstance(loaded, dict):
            cur = self._fresh_cursor(session_ref)
            for k in ("file_path", "file_ino", "prefix_len", "prefix_sha256", "byte_offset"):
                if k in loaded:
                    cur[k] = loaded[k]
            # Persisted byte_offset is always a safe complete-line checkpoint (no raw cross-frame fragment)
            cur["safe_byte_offset"] = int(cur["byte_offset"])
            if isinstance(loaded.get("seen_keys"), list):
                cur["seen_keys"] = [str(x) for x in loaded["seen_keys"][-self._MAX_SEEN_KEYS :]]
            if isinstance(loaded.get("seen_tool_calls"), dict):
                cur["seen_tool_calls"] = dict(loaded["seen_tool_calls"])
            if isinstance(loaded.get("messages"), list):
                cur["messages"] = list(loaded["messages"][-self._MAX_MESSAGES :])
            if isinstance(loaded.get("meta"), dict):
                cur["meta"].update(loaded["meta"])
            self._cursors[session_ref] = cur
            self._pending_bytes.setdefault(session_ref, b"")
            return cur
        cur = self._fresh_cursor(session_ref)
        self._cursors[session_ref] = cur
        self._pending_bytes[session_ref] = b""
        return cur

    def _save_cursor(self, session_ref: str, cur: dict[str, Any]) -> None:
        self._cursors[session_ref] = cur
        if self.cursor_store is not None:
            self.cursor_store.save(f"deepseek_harness:{session_ref}", cur)

    @staticmethod
    def _event_dedup_key(rec: dict[str, Any]) -> str:
        rtype = str(rec.get("type") or "")
        seq = rec.get("seq")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        if rtype == "user/message":
            uid = str(data.get("id") or "").strip()
            if uid:
                return f"user:{uid}"
        elif rtype == "assistant/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            mid = str(msg.get("id") or "").strip()
            if mid:
                return f"assistant:{mid}"
        elif rtype == "tool/call":
            cid = str(data.get("callId") or "").strip()
            if cid:
                return f"tool_call:{cid}"
        elif rtype == "tool/result":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            cid = str(msg.get("toolCallId") or "").strip()
            if cid:
                return f"tool_result:{cid}"
        if seq is not None:
            return f"{rtype}:seq:{seq}"
        canonical = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return f"{rtype}:sha:{_sha256_hex(canonical)[:24]}"

    @staticmethod
    def _extract_visible_text_blocks(content: Any) -> str:
        """Extract ONLY visible `text` blocks; strictly ignore `reasoning`/`thinking`/`thought`."""
        if isinstance(content, str):
            return _redact(content.strip(), 8000)
        if not isinstance(content, list):
            return ""
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            btype = str(item.get("type") or "").lower()
            # STRICT BOUNDARY: ONLY allow visible text blocks; NEVER reasoning/thinking/thought
            if btype in ("text", "input_text", "output_text"):
                txt = str(item.get("text") or "").strip()
                if txt:
                    parts.append(txt)
        return _redact("\n".join(parts), 8000)

    def _apply_record(
        self,
        session_ref: str,
        cur: dict[str, Any],
        seen_set: set[str],
        rec: dict[str, Any],
    ) -> bool:
        """Apply one parsed JSONL event into `cur` with deterministic deduplication. Returns True if new."""
        dkey = self._event_dedup_key(rec)
        meta = cur["meta"]
        if dkey in seen_set:
            meta["duplicates_skipped"] = int(meta.get("duplicates_skipped") or 0) + 1
            return False
        seen_set.add(dkey)
        cur["seen_keys"].append(dkey)
        if len(cur["seen_keys"]) > self._MAX_SEEN_KEYS:
            evicted = cur["seen_keys"].pop(0)
            seen_set.discard(evicted)

        rtype = str(rec.get("type") or "")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        ts_iso = _ms_to_iso(rec.get("time")) or str(rec.get("timestamp") or "")
        if ts_iso:
            meta["last_event_ts"] = ts_iso

        if rtype in ("model/selection", "request/context"):
            if data.get("model"):
                meta["observed_model"] = str(data["model"])
        elif rtype == "session/title":
            if data.get("title"):
                meta["title"] = _redact(str(data["title"]).strip(), 120)
        elif rtype == "turn/start":
            meta["open_turn"] = True
        elif rtype == "turn/end":
            meta["open_turn"] = False
        elif rtype == "user/message":
            txt = self._extract_visible_text_blocks(data.get("content"))
            if txt:
                meta["turn_count"] = int(meta.get("turn_count") or 0) + 1
                if not meta.get("title"):
                    meta["title"] = txt.splitlines()[0][:56]
                meta["last_preview"] = txt.splitlines()[0][:80]
                cur["messages"].append(
                    {
                        "message_id": f"dsh-{session_ref[:8]}-{_sha256_hex(dkey)[:12]}",
                        "conversation_id": session_ref,
                        "role": "user",
                        "sender": "你",
                        "content": txt,
                        "progress_summary": "",
                        "summary_source": "",
                        "tool_calls": [],
                        "model": None,
                        "source_label": self.source_label,
                        "delivery_status": "MIRRORED",
                        "created_at": ts_iso,
                    }
                )
        elif rtype == "assistant/message":
            msg_obj = data.get("message") if isinstance(data.get("message"), dict) else {}
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            if usage:
                meta["input_tokens"] = max(
                    int(meta.get("input_tokens") or 0),
                    int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
                )
                meta["output_tokens"] = max(
                    int(meta.get("output_tokens") or 0),
                    int(usage.get("outputTokens") or usage.get("output_tokens") or 0),
                )
            content_blocks = msg_obj.get("content")
            txt = self._extract_visible_text_blocks(content_blocks)
            tools: list[dict[str, Any]] = []
            seen_tc: dict[str, dict[str, Any]] = cur["seen_tool_calls"]
            if isinstance(content_blocks, list):
                for blk in content_blocks:
                    if isinstance(blk, dict) and str(blk.get("type") or "") == "tool-call":
                        cid = str(blk.get("id") or "").strip()
                        tname = str(blk.get("name") or "tool")
                        if cid and cid in seen_tc:
                            continue
                        entry = {"call_id": cid, "name": tname, "summary": ""}
                        tools.append({"name": tname, "summary": "", "call_id": cid})
                        if cid:
                            seen_tc[cid] = {"name": tname, "summary": "", "msg_id": ""}
            if txt or tools:
                if txt:
                    meta["last_preview"] = txt.splitlines()[0][:80]
                model_name = str(meta.get("observed_model") or "DeepSeek")
                mid = f"dsh-{session_ref[:8]}-{_sha256_hex(dkey)[:12]}"
                for tc in tools:
                    cid = tc.get("call_id") or ""
                    if cid and cid in seen_tc:
                        seen_tc[cid]["msg_id"] = mid
                cur["messages"].append(
                    {
                        "message_id": mid,
                        "conversation_id": session_ref,
                        "role": "assistant",
                        "sender": model_name,
                        "content": txt,
                        "progress_summary": "",
                        "summary_source": "",
                        "tool_calls": [{"name": t["name"], "summary": t["summary"]} for t in tools],
                        "model": model_name,
                        "source_label": self.source_label,
                        "delivery_status": "MIRRORED",
                        "created_at": ts_iso,
                    }
                )
        elif rtype == "tool/call":
            cid = str(data.get("callId") or "").strip()
            tname = str(data.get("name") or "tool")
            seen_tc = cur["seen_tool_calls"]
            if cid and cid in seen_tc:
                # Already recorded via assistant/message `tool-call` block -> deduplicate!
                meta["duplicates_skipped"] = int(meta.get("duplicates_skipped") or 0) + 1
                return False
            model_name = str(meta.get("observed_model") or "DeepSeek")
            mid = f"dsh-{session_ref[:8]}-{_sha256_hex(dkey)[:12]}"
            if cid:
                seen_tc[cid] = {"name": tname, "summary": "", "msg_id": mid}
            cur["messages"].append(
                {
                    "message_id": mid,
                    "conversation_id": session_ref,
                    "role": "tool",
                    "sender": model_name,
                    "content": "",
                    "progress_summary": "",
                    "summary_source": "",
                    "tool_calls": [{"name": tname, "summary": ""}],
                    "model": model_name,
                    "source_label": self.source_label,
                    "delivery_status": "MIRRORED",
                    "created_at": ts_iso,
                }
            )
        elif rtype == "tool/result":
            msg_obj = data.get("message") if isinstance(data.get("message"), dict) else {}
            cid = str(msg_obj.get("toolCallId") or "").strip()
            status_txt = "error" if msg_obj.get("isError") else "ok"
            seen_tc = cur["seen_tool_calls"]
            if cid and cid in seen_tc:
                seen_tc[cid]["summary"] = status_txt
                target_mid = seen_tc[cid].get("msg_id")
                target_name = seen_tc[cid].get("name")
                for m in reversed(cur["messages"]):
                    if m.get("message_id") == target_mid:
                        for tc in m.get("tool_calls") or []:
                            if tc.get("name") == target_name and not tc.get("summary"):
                                tc["summary"] = status_txt
                                break
                        break

        if len(cur["messages"]) > self._MAX_MESSAGES:
            cur["messages"] = cur["messages"][-self._MAX_MESSAGES :]
        if len(cur["seen_tool_calls"]) > 2000:
            # Keep most recent 1500 entries
            for old_k in list(cur["seen_tool_calls"].keys())[:-1500]:
                cur["seen_tool_calls"].pop(old_k, None)
        return True

    def sync_session(self, session_ref: str) -> dict[str, Any] | None:
        """Incrementally sync new complete zstd frames for ONE Owner-selected session."""
        path = self._safe_session_path(session_ref)
        if path is None:
            return None
        try:
            st = path.stat()
            with path.open("rb") as fh:
                head_buf = fh.read(self._PREFIX_MAX)
        except OSError:
            return None

        cur = self._load_cursor(session_ref)
        if not self.is_decompression_available():
            return {
                "cursor": cur,
                "mtime": st.st_mtime,
                "file_size": st.st_size,
                "byte_offset": int(cur["byte_offset"]),
                "safe_byte_offset": int(cur.get("safe_byte_offset", cur["byte_offset"])),
                "partial_tail_bytes": st.st_size,
                "new_frames": 0,
                "new_events": 0,
                "reset_reason": "",
                "resets_count": int(cur["meta"].get("resets_count") or 0),
                "duplicates_skipped": int(cur["meta"].get("duplicates_skipped") or 0),
                "decompression_available": False,
                "decompression_error": _MISSING_ZSTD_NOTICE,
            }

        cur_ino = f"{st.st_dev}:{st.st_ino}" if getattr(st, "st_ino", 0) else ""
        path_str = str(path)
        reset_reason = ""

        if cur["file_path"]:
            if cur["file_path"] != path_str:
                reset_reason = "rotated"
            elif st.st_size < max(int(cur["byte_offset"]), int(cur.get("safe_byte_offset") or 0)):
                reset_reason = "truncated"
            elif cur["file_ino"] and cur_ino and cur["file_ino"] != cur_ino:
                reset_reason = "rotated"
            elif int(cur["prefix_len"]) > 0:
                plen = int(cur["prefix_len"])
                if len(head_buf) < plen or _sha256_bytes(head_buf[:plen]) != cur["prefix_sha256"]:
                    reset_reason = "rotated"
                elif len(head_buf) > plen:
                    cur["prefix_len"] = len(head_buf)
                    cur["prefix_sha256"] = _sha256_bytes(head_buf)

        if reset_reason:
            resets = int(cur["meta"].get("resets_count") or 0) + 1
            cur = self._fresh_cursor(session_ref, resets_count=resets, last_reset_reason=reset_reason)
            self._pending_bytes[session_ref] = b""

        if not cur["file_path"]:
            cur["file_path"] = path_str
            cur["file_ino"] = cur_ino
            cur["prefix_len"] = len(head_buf)
            cur["prefix_sha256"] = _sha256_bytes(head_buf) if head_buf else ""

        offset = int(cur["byte_offset"])
        delta = b""
        if st.st_size > offset:
            try:
                with path.open("rb") as fh:
                    fh.seek(offset)
                    delta = fh.read()
            except OSError:
                return None

        new_events = 0
        new_frames = 0
        consumed = 0
        partial_tail_bytes = 0
        if delta:
            frames, consumed = _decompress_complete_zstd_frames(delta)
            partial_tail_bytes = len(delta) - consumed
            new_frames = len(frames)
            if consumed > 0:
                cur["meta"]["frames_read"] = int(cur["meta"].get("frames_read") or 0) + new_frames
                seen_set = set(cur["seen_keys"])
                # Concatenate raw bytes across frame boundaries BEFORE UTF-8 decoding so split
                # multi-byte UTF-8 characters (e.g. Chinese) never garble; keep leftover ONLY in RAM.
                pending = bytearray(self._pending_bytes.get(session_ref, b""))
                for chunk_bytes, rel_end in frames:
                    pending.extend(chunk_bytes)
                    last_nl = pending.rfind(b"\n")
                    if last_nl != -1:
                        complete_block = bytes(pending[:last_nl])
                        del pending[: last_nl + 1]
                        for raw_line_bytes in complete_block.split(b"\n"):
                            if not raw_line_bytes.strip():
                                continue
                            raw_line = raw_line_bytes.decode("utf-8", errors="replace").strip()
                            if not raw_line:
                                continue
                            try:
                                rec = json.loads(raw_line)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(rec, dict):
                                if self._apply_record(session_ref, cur, seen_set, rec):
                                    new_events += 1
                    frame_end_abs = offset + rel_end
                    cur["byte_offset"] = frame_end_abs
                    # Advance persisted safe checkpoint ONLY when zero unparsed fragment remains
                    if not pending:
                        cur["safe_byte_offset"] = frame_end_abs
                self._pending_bytes[session_ref] = bytes(pending)

        cur["meta"]["partial_tail_bytes"] = partial_tail_bytes
        if reset_reason or consumed > 0 or (offset == 0 and st.st_size == 0):
            self._save_cursor(session_ref, cur)
        else:
            self._cursors[session_ref] = cur

        return {
            "cursor": cur,
            "mtime": st.st_mtime,
            "file_size": st.st_size,
            "byte_offset": int(cur["byte_offset"]),
            "safe_byte_offset": int(cur.get("safe_byte_offset", cur["byte_offset"])),
            "partial_tail_bytes": partial_tail_bytes,
            "new_frames": new_frames,
            "new_events": new_events,
            "reset_reason": reset_reason,
            "resets_count": int(cur["meta"].get("resets_count") or 0),
            "duplicates_skipped": int(cur["meta"].get("duplicates_skipped") or 0),
            "decompression_available": True,
            "decompression_error": "",
        }

    def summarize_conversation(self, session_ref: str, *, now: float | None = None) -> dict[str, Any] | None:
        synced = self.sync_session(session_ref)
        if synced is None:
            return None
        cur = synced["cursor"]
        meta = cur["meta"]
        cur_now = float(now if now is not None else time.time())
        mtime = float(synced["mtime"])
        decomp_ok = bool(synced.get("decompression_available", True))
        decomp_err = str(synced.get("decompression_error") or "")
        live_status = (
            "OFFLINE"
            if not decomp_ok
            else "ACTIVE"
            if (meta.get("open_turn") or (cur_now - mtime) <= self.active_window_seconds)
            else "IDLE"
        )
        mtime_iso = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")
        updated_at = str(meta.get("last_event_ts") or mtime_iso)
        return {
            "conversation_id": session_ref,
            "title": str(meta.get("title") or f"DeepSeek 会话 {session_ref[:8]}"),
            "observed_model": meta.get("observed_model"),
            "live_status": live_status,
            "last_preview": decomp_err if not decomp_ok else str(meta.get("last_preview") or ""),
            "input_tokens": int(meta.get("input_tokens") or 0),
            "output_tokens": int(meta.get("output_tokens") or 0),
            "turn_count": int(meta.get("turn_count") or 0),
            "message_count": len(cur.get("messages") or []),
            "byte_offset": int(synced["byte_offset"]),
            "safe_byte_offset": int(synced["safe_byte_offset"]),
            "partial_tail_bytes": int(synced["partial_tail_bytes"]),
            "resets_count": int(synced["resets_count"]),
            "duplicates_skipped": int(synced["duplicates_skipped"]),
            "decompression_available": decomp_ok,
            "decompression_error": decomp_err,
            "source_label": self.source_label if decomp_ok else self.missing_zstd_source_label,
            "updated_at": updated_at,
            "mtime": mtime,
        }

    def read_visible_messages(
        self,
        session_ref: str,
        *,
        limit: int = 60,
        include_progress_summary: bool = False,
    ) -> list[dict[str, Any]]:
        """Read ONLY visible deduplicated messages & tool calls (ZERO raw internal reasoning)."""
        _ = include_progress_summary  # DeepSeek exposes no verified public summary separate from raw reasoning
        synced = self.sync_session(session_ref)
        if synced is None:
            return []
        msgs = list(synced["cursor"].get("messages") or [])
        return msgs[-max(1, min(limit, 120)) :]


class CodexTranscriptReader:
    """Strictly read-only reader for ONE Owner-selected Codex `rollout-*.jsonl` session file.

    - NEVER auto-scans sessions into overview; only resolves an explicitly selected session ID / stem.
    - NEVER reads `encrypted_content` or raw internal CoT; only reads visible messages, tool calls,
      token usage, and (when opted-in) Codex's explicit public `summary_text` entries.
    """

    source_label = "Codex 本地会话日志（只读）"

    def __init__(self, sessions_dir: Path | str | None = None, *, active_window_seconds: float = 45.0) -> None:
        self.sessions_dir = Path(sessions_dir) if sessions_dir is not None else default_codex_sessions_dir()
        self.active_window_seconds = float(active_window_seconds)

    def _safe_rollout_path(self, session_ref: str) -> Path | None:
        ref = (session_ref or "").strip()
        if not _SAFE_ID.fullmatch(ref) or ref in (".", ".."):
            return None
        if not self.sessions_dir.is_dir():
            return None
        root = self.sessions_dir.resolve()
        # Match either exact stem or filename ending with -<thread_id>.jsonl inside sessions_dir
        matches: list[Path] = []
        try:
            for p in root.rglob("*.jsonl"):
                if not p.is_file():
                    continue
                resolved = p.resolve()
                if root not in resolved.parents:
                    continue
                if resolved.stem == ref or resolved.stem.endswith(f"-{ref}"):
                    matches.append(resolved)
        except OSError:
            return None
        if not matches:
            return None
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0]

    def exists(self, session_ref: str) -> bool:
        return self._safe_rollout_path(session_ref) is not None

    def summarize_conversation(self, session_ref: str, *, now: float | None = None) -> dict[str, Any] | None:
        path = self._safe_rollout_path(session_ref)
        if path is None:
            return None
        cur_now = float(now if now is not None else time.time())
        try:
            mtime = path.stat().st_mtime
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return None

        observed_model: str | None = None
        last_status = "IDLE"
        title = ""
        last_preview = ""
        last_at = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")
        total_in = 0
        total_out = 0
        turn_count = 0

        for raw_line in lines[-260:]:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("timestamp"):
                last_at = str(rec["timestamp"])
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            ptype = payload.get("type")

            if rtype == "turn_context" and payload.get("model"):
                observed_model = str(payload["model"])
            elif rtype == "token_usage_record":
                usage = payload.get("thread_token_usage") or payload.get("usage") or {}
                if isinstance(usage, dict):
                    total_in = max(total_in, int(usage.get("input_tokens") or 0))
                    total_out = max(total_out, int(usage.get("output_tokens") or 0))
            elif rtype == "event_msg" and ptype == "task_started":
                if (cur_now - mtime) <= self.active_window_seconds:
                    last_status = "ACTIVE"
            elif rtype == "event_msg" and ptype == "task_complete":
                last_status = "IDLE"
            elif rtype == "response_item" and ptype == "message":
                role = str(payload.get("role") or "")
                if role not in ("user", "assistant"):
                    continue
                txt = self._extract_message_text(payload.get("content"))
                if txt:
                    turn_count += 1
                    if role == "user" and not title:
                        title = txt.splitlines()[0][:56]
                    last_preview = txt.splitlines()[0][:80]

        if last_status == "IDLE" and (cur_now - mtime) <= self.active_window_seconds:
            last_status = "ACTIVE"
        return {
            "conversation_id": session_ref,
            "title": title or f"Codex 会话 {session_ref[:8]}",
            "observed_model": observed_model,
            "live_status": last_status,
            "last_preview": last_preview,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "turn_count": turn_count,
            "source_label": self.source_label,
            "updated_at": last_at,
            "mtime": mtime,
        }

    @staticmethod
    def _extract_message_text(content: Any) -> str:
        if isinstance(content, str):
            return _redact(content.strip(), 4000)
        if not isinstance(content, list):
            return ""
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                itype = str(item.get("type") or "")
                if itype in ("input_text", "output_text", "text", ""):
                    parts.append(str(item["text"]))
        joined = "\n".join(p.strip() for p in parts if p and p.strip())
        # Filter internal harness/environment injection blocks cleanly
        if joined.lstrip().startswith(("<environment_context>", "<INSTRUCTIONS>", "# AGENTS.md")):
            return ""
        return _redact(joined, 8000)

    def read_visible_messages(
        self,
        session_ref: str,
        *,
        limit: int = 60,
        include_progress_summary: bool = False,
    ) -> list[dict[str, Any]]:
        """Read ONLY visible messages, tool call events, usage, and optional public summary_text (NEVER encrypted_content)."""
        path = self._safe_rollout_path(session_ref)
        if path is None:
            return []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return []

        items: list[dict[str, Any]] = []
        pending_tools: list[dict[str, Any]] = []
        pending_public_summary = ""
        current_model = "Codex"

        for idx, raw_line in enumerate(lines[-320:]):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = str(rec.get("timestamp") or "")
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            ptype = payload.get("type")

            if rtype == "turn_context" and payload.get("model"):
                current_model = str(payload["model"])
            elif rtype == "response_item" and ptype == "reasoning":
                # STRICT BOUNDARY: NEVER read `encrypted_content`; ONLY read explicit public `summary_text` if opted-in
                if include_progress_summary and isinstance(payload.get("summary"), list):
                    pub_texts = [
                        str(s.get("text") or "").strip()
                        for s in payload["summary"]
                        if isinstance(s, dict) and s.get("type") == "summary_text" and s.get("text")
                    ]
                    if pub_texts:
                        pending_public_summary = _redact(" ".join(pub_texts), 320)
            elif rtype == "response_item" and ptype in ("function_call", "custom_tool_call"):
                tname = str(payload.get("name") or "tool")
                tstat = str(payload.get("status") or "")
                pending_tools.append({"name": tname, "summary": tstat})
            elif rtype == "response_item" and ptype == "message":
                role = str(payload.get("role") or "")
                if role not in ("user", "assistant"):
                    continue
                txt = self._extract_message_text(payload.get("content"))
                if not txt and not pending_tools:
                    continue
                items.append(
                    {
                        "message_id": f"codex-{session_ref[:8]}-{idx}",
                        "conversation_id": session_ref,
                        "role": role,
                        "sender": "你" if role == "user" else current_model,
                        "content": txt,
                        "progress_summary": pending_public_summary if (role == "assistant" and include_progress_summary) else "",
                        "summary_source": "Codex 公开摘要" if (role == "assistant" and pending_public_summary and include_progress_summary) else "",
                        "tool_calls": pending_tools if role == "assistant" else [],
                        "model": None if role == "user" else current_model,
                        "source_label": self.source_label,
                        "delivery_status": "MIRRORED",
                        "created_at": ts,
                    }
                )
                if role == "assistant":
                    pending_tools = []
                    pending_public_summary = ""

        if pending_tools:
            items.append(
                {
                    "message_id": f"codex-{session_ref[:8]}-tools",
                    "conversation_id": session_ref,
                    "role": "tool",
                    "sender": current_model,
                    "content": "",
                    "progress_summary": pending_public_summary if include_progress_summary else "",
                    "summary_source": "Codex 公开摘要" if (pending_public_summary and include_progress_summary) else "",
                    "tool_calls": pending_tools,
                    "model": current_model,
                    "source_label": self.source_label,
                    "delivery_status": "MIRRORED",
                    "created_at": "",
                }
            )
        return items[-max(1, min(limit, 120)) :]


class AntigravityTranscriptReader:
    """Strictly read-only reader for Owner-selected Antigravity `transcript.jsonl` logs.

    NEVER auto-scans brain_dir and NEVER collects or returns raw `thinking` fields.
    """

    def __init__(self, brain_dir: Path | str | None = None, *, active_window_seconds: float = 45.0) -> None:
        self.brain_dir = Path(brain_dir) if brain_dir is not None else default_antigravity_brain_dir()
        self.active_window_seconds = float(active_window_seconds)

    def _safe_transcript_path(self, conversation_id: str) -> Path | None:
        cid = (conversation_id or "").strip()
        if not _SAFE_ID.fullmatch(cid) or cid in (".", ".."):
            return None
        if not self.brain_dir.is_dir():
            return None
        root = self.brain_dir.resolve()
        candidate = (root / cid / ".system_generated" / "logs" / "transcript.jsonl").resolve()
        if root not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None

    def exists(self, conversation_id: str) -> bool:
        return self._safe_transcript_path(conversation_id) is not None

    def summarize_conversation(self, conversation_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        tpath = self._safe_transcript_path(conversation_id)
        if tpath is None:
            return None
        cur_now = float(now if now is not None else time.time())
        try:
            mtime = tpath.stat().st_mtime
            with tpath.open("r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return None

        observed_model: str | None = None
        last_status = "IDLE"
        title = ""
        last_preview = ""
        last_at = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")
        total_in = 0
        total_out = 0
        cache_read = 0
        turn_count = 0

        for line in lines[-220:]:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            if rec.get("model"):
                observed_model = str(rec["model"])
            if rec.get("created_at"):
                last_at = str(rec["created_at"])
            if isinstance(rec.get("input_tokens"), int):
                total_in = max(total_in, rec["input_tokens"])
            if isinstance(rec.get("output_tokens"), int):
                total_out += rec["output_tokens"]
            if isinstance(rec.get("cache_read_tokens"), int):
                cache_read = max(cache_read, rec["cache_read_tokens"])

            if rtype == "USER_INPUT":
                txt = _extract_visible_user_text(str(rec.get("content") or ""))
                if txt:
                    turn_count += 1
                    if not title:
                        title = txt.splitlines()[0][:56]
                    last_preview = txt.splitlines()[0][:80]
            elif rtype == "PLANNER_RESPONSE":
                turn_count += 1
                if rec.get("status") == "RUNNING":
                    last_status = "ACTIVE"
                elif rec.get("tool_calls"):
                    last_status = "RUNNING_TOOL" if (cur_now - mtime) <= self.active_window_seconds else "IDLE"
                content = str(rec.get("content") or "").strip()
                if content:
                    last_preview = _redact(content.splitlines()[0], 80)

        if last_status == "IDLE" and (cur_now - mtime) <= self.active_window_seconds:
            last_status = "ACTIVE"
        return {
            "conversation_id": conversation_id,
            "title": title or f"选定会话 {conversation_id[:8]}",
            "observed_model": observed_model,
            "live_status": last_status,
            "last_preview": last_preview,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cache_read_tokens": cache_read,
            "turn_count": turn_count,
            "updated_at": last_at,
            "mtime": mtime,
        }

    def read_visible_messages(
        self,
        conversation_id: str,
        *,
        limit: int = 60,
        include_progress_summary: bool = False,
    ) -> list[dict[str, Any]]:
        """Return ONLY visible user/assistant messages, public tool events, usage, and optional
        public progress summary derived strictly from visible events (NEVER raw thinking)."""
        path = self._safe_transcript_path(conversation_id)
        if path is None:
            return []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return []

        items: list[dict[str, Any]] = []
        for idx, raw_line in enumerate(lines[-260:]):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            step_idx = rec.get("step_index", idx)
            created_at = str(rec.get("created_at") or "")
            if rtype == "USER_INPUT":
                txt = _extract_visible_user_text(str(rec.get("content") or ""))
                if not txt:
                    continue
                items.append(
                    {
                        "message_id": f"agy-{conversation_id[:8]}-{step_idx}",
                        "conversation_id": conversation_id,
                        "role": "user",
                        "sender": "你",
                        "content": txt,
                        "tool_calls": [],
                        "model": None,
                        "usage": None,
                        "delivery_status": "MIRRORED",
                        "created_at": created_at,
                    }
                )
            elif rtype == "PLANNER_RESPONSE":
                content = _redact(str(rec.get("content") or "").strip(), 8000)
                tcalls = []
                for tc in rec.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "tool")
                    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    summary_arg = args.get("toolSummary") or args.get("focus") or ""
                    tcalls.append({"name": tname, "summary": _redact(str(summary_arg).strip('"'), 120)})
                # Skip turns that contain neither visible content nor tool events (never leak raw thinking)
                if not content and not tcalls:
                    continue
                prog_summary = ""
                if include_progress_summary:
                    if tcalls:
                        summaries = [tc["summary"] or tc["name"] for tc in tcalls[:3]]
                        prog_summary = _redact(f"执行可见工具：{', '.join(summaries)}", 240)
                    elif content:
                        prog_summary = _redact(content.splitlines()[0], 180)
                items.append(
                    {
                        "message_id": f"agy-{conversation_id[:8]}-{step_idx}",
                        "conversation_id": conversation_id,
                        "role": "assistant" if content else "tool",
                        "sender": str(rec.get("model") or "Antigravity"),
                        "content": content,
                        "progress_summary": prog_summary,
                        "tool_calls": tcalls,
                        "model": rec.get("model"),
                        "usage": {
                            "input_tokens": int(rec.get("input_tokens") or 0),
                            "output_tokens": int(rec.get("output_tokens") or 0),
                            "cache_read_tokens": int(rec.get("cache_read_tokens") or 0),
                        },
                        "delivery_status": "MIRRORED",
                        "created_at": created_at,
                    }
                )
        return items[-max(1, min(limit, 120)) :]


class CockpitAgentApiProtocol(Protocol):
    def send_message(self, conversation_id: str, content: str, *, title: str = "MeowAI Cockpit", as_user: bool = False) -> dict[str, Any]: ...
    def new_conversation(self, prompt: str, *, model: str | None = None, title: str | None = None) -> dict[str, Any]: ...


class LiveAntigravityDriver:
    """Wrapper over official local `agentapi` CLI."""

    def __init__(self, binary: str | None = None, *, timeout_seconds: float = 45.0) -> None:
        resolved = binary or shutil.which("agentapi")
        if not resolved:
            default_win = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.bat"
            if default_win.is_file():
                resolved = str(default_win)
        self._base = RealAgentApiClient(binary=resolved, timeout_seconds=timeout_seconds)

    def send_message(
        self,
        conversation_id: str,
        content: str,
        *,
        title: str = "MeowAI Cockpit",
        as_user: bool = False,
    ) -> dict[str, Any]:
        return self._base.send_message(conversation_id, content, title=title, as_user=as_user)

    def new_conversation(
        self,
        prompt: str,
        *,
        model: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        args = ["new-conversation"]
        if model:
            args.append(f"--model={model}")
        if title:
            args.append(f"--title={title}")
        args.append(prompt)
        proc = self._base._run(*args)
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", combined, re.I)
        if not m:
            raise EngineError(502, "UNAVAILABLE", f"agentapi new-conversation returned no conversation_id: {combined[:240]}")
        return {"conversation_id": m.group(0), "stdout": combined.strip()}


class CockpitService:
    """Unified multi-model live session cockpit backed by V1ControlEngine's SQLite DB."""

    def __init__(
        self,
        engine: V1ControlEngine,
        *,
        transcript_reader: AntigravityTranscriptReader | None = None,
        codex_reader: CodexTranscriptReader | None = None,
        deepseek_reader: DeepSeekZstdTranscriptReader | None = None,
        agy_driver: CockpitAgentApiProtocol | None = None,
        clock=None,
    ) -> None:
        self.engine = engine
        self.reader = transcript_reader or AntigravityTranscriptReader()
        self.codex_reader = codex_reader or CodexTranscriptReader()
        cursor_store = _SQLiteReaderCursorStore(engine)
        self.deepseek_reader = deepseek_reader or DeepSeekZstdTranscriptReader(cursor_store=cursor_store)
        self.deepseek_reader.attach_cursor_store(cursor_store)
        self.agy: CockpitAgentApiProtocol = agy_driver or LiveAntigravityDriver()
        self._clock = clock or time.time

    def _profile_map(self) -> dict[str, dict[str, Any]]:
        return {m["model_id"]: dict(m) for m in self.engine.profiles.list_profiles()}

    def _require_profile(self, model_id: str) -> dict[str, Any]:
        profiles = self._profile_map()
        if model_id not in profiles:
            raise EngineError(404, "MODEL_NOT_FOUND", f"unknown model_id: {model_id}")
        return profiles[model_id]

    def _assert_not_paused(self, prof: dict[str, Any]) -> None:
        if prof.get("status") == "PAUSED":
            raise EngineError(
                403,
                "MODEL_PAUSED",
                f"{prof.get('display_name', prof['model_id'])} 本周处于 PAUSED 状态，服务端禁止新建、发送或唤醒（历史选定会话仅可只读查看）",
            )

    def _presence_rows(self) -> dict[str, dict[str, Any]]:
        with self.engine._lock:
            rows = self.engine._conn.execute("SELECT * FROM cockpit_presence").fetchall()
        return {str(r["model_id"]): dict(r) for r in rows}

    def list_selected_sessions(self, *, model_id: str | None = None) -> list[dict[str, Any]]:
        with self.engine._lock:
            if model_id:
                rows = self.engine._conn.execute(
                    "SELECT * FROM cockpit_selected_sessions WHERE model_id=? ORDER BY created_at DESC",
                    (model_id,),
                ).fetchall()
            else:
                rows = self.engine._conn.execute(
                    "SELECT * FROM cockpit_selected_sessions ORDER BY created_at DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def select_session(
        self,
        *,
        conversation_id: str,
        model_id: str,
        title: str = "",
        actor: str = "owner",
        show_progress_summary: bool = False,
    ) -> dict[str, Any]:
        cid = conversation_id.strip()
        if not _SAFE_ID.fullmatch(cid) or cid in (".", ".."):
            raise EngineError(422, "INVALID_REQUEST", "conversation_id 格式无效")
        prof = self._require_profile(model_id)
        client_app = prof.get("client_app") or "mcp"
        summary = None
        if client_app == "antigravity":
            if not self.reader.exists(cid):
                raise EngineError(404, "CONVERSATION_NOT_FOUND", f"本机未找到选定 Antigravity 会话日志：{cid}")
            summary = self.reader.summarize_conversation(cid, now=self._clock())
        elif client_app == "chatgpt":
            if not self.codex_reader.exists(cid):
                raise EngineError(404, "CONVERSATION_NOT_FOUND", f"本机未找到选定 Codex 会话日志：{cid}")
            summary = self.codex_reader.summarize_conversation(cid, now=self._clock())
        elif client_app == "deepseek_harness":
            if not self.deepseek_reader.exists(cid):
                raise EngineError(404, "CONVERSATION_NOT_FOUND", f"本机未找到选定 DeepSeek 会话日志：{cid}")
            summary = self.deepseek_reader.summarize_conversation(cid, now=self._clock())
        resolved_title = title.strip() or (summary["title"] if summary else f"选定会话 {cid[:8]}")
        now_iso = _utc_now_iso()
        flag = 1 if show_progress_summary else 0
        with self.engine._lock:
            self.engine._conn.execute(
                """
                INSERT INTO cockpit_selected_sessions(
                    conversation_id, model_id, client_app, title, selected_by, show_progress_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    model_id=excluded.model_id,
                    title=excluded.title,
                    show_progress_summary=excluded.show_progress_summary
                """,
                (cid, model_id, client_app, resolved_title[:120], actor, flag, now_iso),
            )
            self.engine._conn.commit()
        return {
            "conversation_id": cid,
            "model_id": model_id,
            "client_app": client_app,
            "title": resolved_title[:120],
            "selected_by": actor,
            "show_progress_summary": bool(flag),
            "created_at": now_iso,
        }

    def set_session_progress_summary(
        self,
        *,
        conversation_id: str,
        model_id: str,
        enabled: bool,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Per-session Owner switch enabling or disabling visible progress summary display."""
        cid = conversation_id.strip()
        if not _SAFE_ID.fullmatch(cid) or cid in (".", ".."):
            raise EngineError(422, "INVALID_REQUEST", "conversation_id 格式无效")
        prof = self._require_profile(model_id)
        client_app = prof.get("client_app") or "mcp"
        flag = 1 if enabled else 0
        now_iso = _utc_now_iso()
        with self.engine._lock:
            existing = self.engine._conn.execute(
                "SELECT * FROM cockpit_selected_sessions WHERE conversation_id=?",
                (cid,),
            ).fetchone()
            if existing is None:
                if client_app == "antigravity":
                    raise EngineError(403, "SESSION_NOT_SELECTED", f"请先选定 Antigravity 会话 {cid} 再开启进展摘要")
                self.engine._conn.execute(
                    """
                    INSERT INTO cockpit_selected_sessions(
                        conversation_id, model_id, client_app, title, selected_by, show_progress_summary, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, model_id, client_app, f"MCP 会话 {cid[:16]}", actor, flag, now_iso),
                )
            else:
                self.engine._conn.execute(
                    "UPDATE cockpit_selected_sessions SET show_progress_summary=? WHERE conversation_id=?",
                    (flag, cid),
                )
            self.engine._conn.commit()
        return {"conversation_id": cid, "model_id": model_id, "show_progress_summary": bool(flag)}

    def _session_shows_progress_summary(self, conversation_id: str) -> bool:
        if not conversation_id:
            return False
        with self.engine._lock:
            row = self.engine._conn.execute(
                "SELECT show_progress_summary FROM cockpit_selected_sessions WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
        return bool(row and int(row["show_progress_summary"]) == 1)

    def unselect_session(self, *, conversation_id: str) -> dict[str, Any]:
        cid = conversation_id.strip()
        with self.engine._lock:
            cur = self.engine._conn.execute(
                "DELETE FROM cockpit_selected_sessions WHERE conversation_id=?",
                (cid,),
            )
            self.engine._conn.commit()
        return {"conversation_id": cid, "removed": cur.rowcount > 0}

    def _is_session_selected(self, conversation_id: str, model_id: str) -> bool:
        with self.engine._lock:
            row = self.engine._conn.execute(
                "SELECT 1 FROM cockpit_selected_sessions WHERE conversation_id=? AND model_id=?",
                (conversation_id, model_id),
            ).fetchone()
        return row is not None

    def _has_active_mcp_binding(
        self,
        *,
        model_id: str,
        session_id: str,
        client_app: str | None = None,
    ) -> bool:
        now = float(self._clock())
        with self.engine._lock:
            if client_app:
                row = self.engine._conn.execute(
                    """
                    SELECT 1 FROM cockpit_mcp_bindings
                    WHERE client_app=? AND model_id=? AND session_id=? AND status='ACTIVE'
                      AND (expires_at IS NULL OR expires_at > ?)
                    LIMIT 1
                    """,
                    (client_app, model_id, session_id, now),
                ).fetchone()
            else:
                row = self.engine._conn.execute(
                    """
                    SELECT 1 FROM cockpit_mcp_bindings
                    WHERE model_id=? AND session_id=? AND status='ACTIVE'
                      AND (expires_at IS NULL OR expires_at > ?)
                    LIMIT 1
                    """,
                    (model_id, session_id, now),
                ).fetchone()
        return row is not None

    def _is_target_session_bound(self, model_id: str, conversation_id: str) -> bool:
        if not model_id or not conversation_id:
            return False
        prof = self._profile_map().get(model_id)
        if not prof:
            return False
        client_app = prof.get("client_app") or "mcp"
        if client_app == "antigravity":
            return self._is_session_selected(conversation_id, model_id)
        return self._has_active_mcp_binding(model_id=model_id, session_id=conversation_id, client_app=client_app)

    def _verify_source_session(self, source_model_id: str, source_conversation_id: str) -> dict[str, Any]:
        mid = source_model_id.strip()
        cid = source_conversation_id.strip()
        if not _SAFE_ID.fullmatch(cid) or cid in (".", ".."):
            raise EngineError(422, "INVALID_REQUEST", "source_conversation_id 格式无效")
        prof = self._require_profile(mid)
        client_app = prof.get("client_app") or "mcp"
        verified = (
            self._is_session_selected(cid, mid)
            or self._has_active_mcp_binding(model_id=mid, session_id=cid, client_app=client_app)
            or (client_app == "antigravity" and self.reader.exists(cid))
            or (client_app == "chatgpt" and self.codex_reader.exists(cid))
            or (client_app == "deepseek_harness" and self.deepseek_reader.exists(cid))
        )
        if not verified:
            raise EngineError(
                422,
                "SOURCE_SESSION_UNVERIFIED",
                f"无法核验来源会话 {mid}/{cid}，服务端拒绝写入未经验证的来源会话引用",
            )
        return {
            "source_client_app": client_app,
            "source_model_id": mid,
            "source_conversation_id": cid,
            "source_verified": True,
            "display_name": prof.get("display_name") or mid,
        }

    def _build_reply_target(
        self,
        *,
        source_client_app: str,
        source_model_id: str,
        source_conversation_id: str,
        source_verified: bool,
    ) -> dict[str, Any] | None:
        if not source_verified or not source_model_id or not source_conversation_id:
            return None
        prof = self._profile_map().get(source_model_id)
        client_app = source_client_app or (prof.get("client_app") if prof else "") or "mcp"
        bound = self._is_target_session_bound(source_model_id, source_conversation_id)
        can_bind_local = client_app == "antigravity" and self.reader.exists(source_conversation_id)
        return {
            "client_app": client_app,
            "model_id": source_model_id,
            "display_name": (prof.get("display_name") if prof else None) or source_model_id,
            "conversation_id": source_conversation_id,
            "verified": True,
            "bound": bound,
            "paused": bool(prof and prof.get("status") == "PAUSED"),
            "can_bind_local": can_bind_local,
        }

    def _build_recipient_summary(self, model_id: str, conversation_id: str) -> dict[str, Any] | None:
        if not model_id or not conversation_id:
            return None
        prof = self._profile_map().get(model_id)
        return {
            "client_app": (prof.get("client_app") if prof else "") or "mcp",
            "model_id": model_id,
            "display_name": (prof.get("display_name") if prof else None) or model_id,
            "conversation_id": conversation_id,
        }

    # --- Scoped MCP Credential Management ---

    def issue_mcp_binding(
        self,
        *,
        client_app: str,
        model_id: str,
        session_id: str,
        ttl_seconds: float = 86400.0,
    ) -> dict[str, Any]:
        prof = self._require_profile(model_id)
        expected_app = prof.get("client_app") or ""
        if expected_app and client_app != expected_app:
            raise EngineError(422, "CLIENT_MODEL_MISMATCH", f"model {model_id} belongs to {expected_app}, not {client_app}")
        sid = session_id.strip()
        if not _SAFE_ID.fullmatch(sid):
            raise EngineError(422, "INVALID_REQUEST", "session_id 格式无效")

        binding_id = uuid4().hex
        raw_token = f"mcp-{client_app[:6]}-{secrets.token_urlsafe(24)}"
        token_hash = _sha256_hex(raw_token)
        now = float(self._clock())
        now_iso = _utc_now_iso()
        expires_at = now + float(ttl_seconds)

        with self.engine._lock:
            self.engine._conn.execute(
                """
                INSERT INTO cockpit_mcp_bindings(
                    binding_id, client_app, model_id, session_id, token_hash, status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (binding_id, client_app, model_id, sid, token_hash, now_iso, expires_at),
            )
            self.engine._conn.commit()
        return {
            "binding_id": binding_id,
            "client_app": client_app,
            "model_id": model_id,
            "session_id": sid,
            "mcp_token": raw_token,
            "expires_at": expires_at,
            "created_at": now_iso,
        }

    def list_mcp_bindings(self) -> list[dict[str, Any]]:
        with self.engine._lock:
            rows = self.engine._conn.execute(
                """
                SELECT binding_id, client_app, model_id, session_id, status, created_at, expires_at
                FROM cockpit_mcp_bindings ORDER BY created_at DESC LIMIT 50
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_mcp_binding(self, binding_id: str) -> dict[str, str]:
        """Disable a credential in place while retaining its binding history."""
        with self.engine._lock:
            row = self.engine._conn.execute(
                "UPDATE cockpit_mcp_bindings SET status='REVOKED' WHERE binding_id=?", (binding_id,)
            )
            if row.rowcount == 0:
                raise EngineError(404, "MCP_BINDING_NOT_FOUND", "MCP 绑定不存在")
            self.engine._conn.commit()
        return {"binding_id": binding_id, "status": "REVOKED"}

    def active_mcp_bindings(self, *, now: float, binding_id: str | None = None) -> list[dict[str, Any]]:
        """Active binding metadata for server-side organization checks."""
        query = (
            "SELECT binding_id, client_app, model_id, session_id FROM cockpit_mcp_bindings "
            "WHERE status='ACTIVE' AND (expires_at IS NULL OR expires_at>?)"
        )
        params = (now,)
        if binding_id is not None:
            query += " AND binding_id=?"
            params += (binding_id,)
        with self.engine._lock:
            return [dict(row) for row in self.engine._conn.execute(query, params)]

    def verify_mcp_binding(self, raw_token: str) -> dict[str, Any]:
        tok = (raw_token or "").strip()
        if not tok:
            raise EngineError(401, "AUTH_FAILED", "缺少 MCP 绑定凭据")
        digest = _sha256_hex(tok)
        with self.engine._lock:
            row = self.engine._conn.execute(
                "SELECT * FROM cockpit_mcp_bindings WHERE token_hash=?",
                (digest,),
            ).fetchone()
        if row is None or not secrets.compare_digest(str(row["token_hash"]), digest):
            raise EngineError(401, "AUTH_FAILED", "无效的 MCP 绑定凭据")
        rec = dict(row)
        if rec["status"] != "ACTIVE":
            raise EngineError(403, "BINDING_REVOKED", "MCP 绑定凭据已吊销")
        if rec["expires_at"] is not None and float(rec["expires_at"]) <= float(self._clock()):
            raise EngineError(401, "AUTH_FAILED", "MCP 绑定凭据已过期")
        return rec

    def _check_binding_scope(
        self,
        binding: dict[str, Any],
        *,
        client_app: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        if client_app and client_app != binding["client_app"]:
            raise EngineError(403, "CREDENTIAL_SCOPE_MISMATCH", f"凭据绑定客户端为 {binding['client_app']}，拒绝越权操作 {client_app}")
        if model_id and model_id != binding["model_id"]:
            raise EngineError(403, "CREDENTIAL_SCOPE_MISMATCH", f"凭据绑定模型为 {binding['model_id']}，拒绝越权操作 {model_id}")
        if session_id and session_id != binding["session_id"]:
            raise EngineError(403, "CREDENTIAL_SCOPE_MISMATCH", f"凭据绑定会话为 {binding['session_id']}，拒绝越权操作 {session_id}")

    def state_signature(self) -> str:
        with self.engine._lock:
            msg_row = self.engine._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS s, COUNT(*) AS c, COALESCE(MAX(acked_at), '') AS a FROM cockpit_messages"
            ).fetchone()
            pres_row = self.engine._conn.execute(
                "SELECT COALESCE(MAX(updated_at), '') AS u, COUNT(*) AS c FROM cockpit_presence"
            ).fetchone()
            sel_rows = self.engine._conn.execute(
                "SELECT conversation_id, client_app FROM cockpit_selected_sessions ORDER BY created_at DESC LIMIT 8"
            ).fetchall()
        top_mtime = 0.0
        extra_sig_parts: list[str] = []
        for r in sel_rows:
            cid = str(r["conversation_id"])
            app = str(r["client_app"])
            s = (
                self.reader.summarize_conversation(cid, now=self._clock())
                if app == "antigravity"
                else self.codex_reader.summarize_conversation(cid, now=self._clock())
                if app == "chatgpt"
                else self.deepseek_reader.summarize_conversation(cid, now=self._clock())
                if app == "deepseek_harness"
                else None
            )
            if s:
                top_mtime = max(top_mtime, round(float(s["mtime"]), 1))
                if app == "deepseek_harness":
                    extra_sig_parts.append(
                        f"{cid[:8]}:{s.get('byte_offset', 0)}:{s.get('message_count', 0)}:{s.get('resets_count', 0)}"
                    )
        extra_sig = ",".join(extra_sig_parts)
        return f"{msg_row['s']}:{msg_row['c']}:{msg_row['a']}:{pres_row['u']}:{pres_row['c']}:{len(sel_rows)}:{top_mtime}:{extra_sig}"

    def list_overview(self) -> dict[str, Any]:
        now = float(self._clock())
        profiles = self.engine.profiles.list_profiles()
        pools = {p["pool_id"]: p for p in self.engine.list_pool_states()}
        presence = self._presence_rows()
        selected = self.list_selected_sessions()
        bindings = self.list_mcp_bindings()

        # Summarize ONLY Owner-selected Antigravity sessions (zero auto-scanning!)
        selected_enriched: list[dict[str, Any]] = []
        latest_selected_by_model: dict[str, dict[str, Any]] = {}
        for sel in selected:
            entry = dict(sel)
            if sel["client_app"] == "antigravity":
                summ = self.reader.summarize_conversation(sel["conversation_id"], now=now)
                if summ:
                    entry.update(summ)
                    entry["title"] = sel["title"] or summ["title"]
            elif sel["client_app"] == "chatgpt":
                summ = self.codex_reader.summarize_conversation(sel["conversation_id"], now=now)
                if summ:
                    entry.update(summ)
                    entry["title"] = sel["title"] or summ["title"]
            elif sel["client_app"] == "deepseek_harness":
                summ = self.deepseek_reader.summarize_conversation(sel["conversation_id"], now=now)
                if summ:
                    entry.update(summ)
                    entry["title"] = sel["title"] or summ["title"]
            selected_enriched.append(entry)
            if sel["model_id"] not in latest_selected_by_model:
                latest_selected_by_model[sel["model_id"]] = entry

        active_binding_by_model: dict[str, dict[str, Any]] = {}
        for b in bindings:
            if (
                b["status"] == "ACTIVE"
                and (b["expires_at"] is None or float(b["expires_at"]) > now)
                and b["model_id"] not in active_binding_by_model
            ):
                active_binding_by_model[b["model_id"]] = b

        with self.engine._lock:
            lease_rows = self.engine._conn.execute(
                """
                SELECT model_id, COUNT(*) AS cnt, MAX(lease_expires_at) AS max_exp
                FROM cockpit_messages
                WHERE delivery_status='LEASED' AND lease_expires_at IS NOT NULL AND lease_expires_at > ?
                GROUP BY model_id
                """,
                (now,),
            ).fetchall()
        active_leases_by_model = {
            str(r["model_id"]): (int(r["cnt"]), float(r["max_exp"]))
            for r in lease_rows
        }

        models_out: list[dict[str, Any]] = []
        for prof in profiles:
            mid = prof["model_id"]
            client_app = prof.get("client_app") or "mcp"
            pool_info = pools.get(prof["pool"], {})
            pres = presence.get(mid)
            sel_info = latest_selected_by_model.get(mid)
            bound = active_binding_by_model.get(mid)

            mcp_online = bool(
                pres and pres.get("channel_type") == "mcp"
                and (now - float(pres.get("last_seen_at") or 0)) <= COCKPIT_HEARTBEAT_TTL_SECONDS
                and self._has_active_mcp_binding(
                    model_id=mid, client_app=client_app,
                    session_id=pres.get("active_conversation_id") or "",
                )
            )
            if prof.get("status") == "PAUSED":
                live_status = "PAUSED"
                activity = "本周已暂停（服务端禁止新建/发送/唤醒；选定历史会话仅可只读）"
                channel_label = "Antigravity 内置（只读暂停）" if client_app == "antigravity" else "MCP 插件（只读暂停）"
            elif client_app == "antigravity" and sel_info and not mcp_online:
                live_status = str(sel_info.get("live_status") or "IDLE")
                activity = str(sel_info.get("last_preview") or "已镜像 Owner 选定会话")
                channel_label = "Antigravity 选定镜像"
            elif client_app == "chatgpt" and sel_info and not mcp_online:
                live_status = str(sel_info.get("live_status") or "IDLE")
                activity = str(sel_info.get("last_preview") or "已镜像 Owner 选定 Codex 会话")
                channel_label = "Codex 选定日志镜像"
            elif client_app == "deepseek_harness" and sel_info and not mcp_online:
                if sel_info.get("decompression_available") is False:
                    live_status = "OFFLINE"
                    activity = str(sel_info.get("decompression_error") or _MISSING_ZSTD_NOTICE)
                    channel_label = "DeepSeek 日志（缺少解压支持）"
                else:
                    live_status = str(sel_info.get("live_status") or "IDLE")
                    activity = str(sel_info.get("last_preview") or "已镜像 Owner 选定 DeepSeek 会话")
                    channel_label = "DeepSeek 选定日志镜像"
            elif mcp_online and pres:
                live_status = str(pres.get("live_status") or "IDLE")
                activity = str(pres.get("activity") or "MCP 插件已在线")
                if client_app == "chatgpt" and sel_info:
                    channel_label = "Codex MCP + 日志"
                elif client_app == "deepseek_harness" and sel_info:
                    channel_label = "DeepSeek MCP + 日志"
                else:
                    channel_label = "MCP 插件在线"
            elif client_app == "antigravity":
                live_status = "STANDBY"
                activity = "未选定镜像会话（可按 ID 绑定或直接新建）"
                channel_label = "Antigravity 待选定会话"
            else:
                live_status = "OFFLINE"
                activity = f"已绑定会话 {bound['session_id']}，等待 MCP 心跳" if bound else "等待绑定客户端会话与 MCP 接入"
                channel_label = "待接入 MCP 插件"

            active_conv = (
                (pres.get("active_conversation_id") if mcp_online and pres else "")
                or (sel_info["conversation_id"] if sel_info else "")
                or (bound["session_id"] if bound else "")
            )
            lease_cnt, lease_exp = active_leases_by_model.get(mid, (0, None))
            models_out.append(
                {
                    "model_id": mid,
                    "display_name": prof.get("display_name") or mid,
                    "client_app": client_app,
                    "pool": prof["pool"],
                    "pool_availability": pool_info.get("effective_availability", "UNKNOWN"),
                    "profile_status": prof["status"],
                    "read_only": prof.get("status") == "PAUSED",
                    "live_status": live_status,
                    "channel_label": channel_label,
                    "mcp_online": mcp_online,
                    "bound_session_id": bound["session_id"] if bound else "",
                    "active_lease_count": lease_cnt,
                    "active_lease_expires_at": lease_exp,
                    "activity": activity,
                    "active_conversation_id": active_conv,
                    "observed_model": (sel_info.get("observed_model") if sel_info else None) or (pres.get("observed_model") if pres else None),
                    "input_tokens": int((sel_info.get("input_tokens") if sel_info else 0) or (pres.get("input_tokens") if pres else 0)),
                    "output_tokens": int((sel_info.get("output_tokens") if sel_info else 0) or (pres.get("output_tokens") if pres else 0)),
                    "updated_at": (sel_info.get("updated_at") if sel_info else None) or (pres.get("updated_at") if pres else None),
                }
            )

        return {
            "models": models_out,
            "selected_sessions": selected_enriched,
            "mcp_bindings": bindings,
        }

    def get_messages(self, *, model_id: str, conversation_id: str = "", limit: int = 80) -> dict[str, Any]:
        prof = self._require_profile(model_id)
        client_app = prof.get("client_app") or ""
        resolved_conv = conversation_id.strip()
        mirrored: list[dict[str, Any]] = []
        event_source = "MCP 通道"
        last_updated = ""
        decompression_missing = False
        decompression_notice = ""
        if client_app == "antigravity":
            selected = self.list_selected_sessions(model_id=model_id)
            if resolved_conv:
                if not self._is_session_selected(resolved_conv, model_id):
                    raise EngineError(403, "SESSION_NOT_SELECTED", f"会话 {resolved_conv} 未被 Owner 选定镜像")
            elif selected:
                resolved_conv = selected[0]["conversation_id"]
        elif client_app in ("chatgpt", "deepseek_harness"):
            selected = self.list_selected_sessions(model_id=model_id)
            if not resolved_conv:
                if selected:
                    resolved_conv = selected[0]["conversation_id"]
                else:
                    bindings = [b for b in self.list_mcp_bindings() if b["model_id"] == model_id and b["status"] == "ACTIVE"]
                    if bindings:
                        resolved_conv = bindings[0]["session_id"]
        elif not resolved_conv:
            bindings = [b for b in self.list_mcp_bindings() if b["model_id"] == model_id and b["status"] == "ACTIVE"]
            if bindings:
                resolved_conv = bindings[0]["session_id"]

        show_summary = self._session_shows_progress_summary(resolved_conv)
        if client_app == "antigravity" and resolved_conv:
            event_source = "Antigravity 本地会话日志（只读）"
            summ = self.reader.summarize_conversation(resolved_conv, now=self._clock())
            if summ:
                last_updated = str(summ.get("updated_at") or "")
            mirrored = self.reader.read_visible_messages(
                resolved_conv,
                limit=limit,
                include_progress_summary=show_summary,
            )
        elif client_app == "chatgpt" and resolved_conv and self._is_session_selected(resolved_conv, model_id):
            if self.codex_reader.exists(resolved_conv):
                event_source = self.codex_reader.source_label
                summ = self.codex_reader.summarize_conversation(resolved_conv, now=self._clock())
                if summ:
                    last_updated = str(summ.get("updated_at") or "")
                mirrored = self.codex_reader.read_visible_messages(
                    resolved_conv,
                    limit=limit,
                    include_progress_summary=show_summary,
                )
        elif client_app == "deepseek_harness" and resolved_conv and self._is_session_selected(resolved_conv, model_id):
            if self.deepseek_reader.exists(resolved_conv):
                summ = self.deepseek_reader.summarize_conversation(resolved_conv, now=self._clock())
                if summ:
                    last_updated = str(summ.get("updated_at") or "")
                    if summ.get("decompression_available") is False:
                        decompression_missing = True
                        decompression_notice = str(summ.get("decompression_error") or _MISSING_ZSTD_NOTICE)
                        event_source = self.deepseek_reader.missing_zstd_source_label
                    else:
                        event_source = self.deepseek_reader.source_label
                        mirrored = self.deepseek_reader.read_visible_messages(
                            resolved_conv,
                            limit=limit,
                            include_progress_summary=show_summary,
                        )
                else:
                    event_source = self.deepseek_reader.source_label

        select_messages = """
            SELECT msg.*, target.delivery_status AS target_delivery_status, target.acked_at AS target_acked_at
            FROM cockpit_messages AS msg
            LEFT JOIN cockpit_messages AS target ON target.message_id = msg.target_message_id
            WHERE msg.model_id=?
        """
        params: tuple[Any, ...] = (model_id,)
        if resolved_conv:
            select_messages += " AND (msg.conversation_id=? OR msg.session_id=?)"
            params += (resolved_conv, resolved_conv)
        with self.engine._lock:
            rows = self.engine._conn.execute(
                select_messages + " ORDER BY msg.seq DESC LIMIT ?", (*params, limit)
            ).fetchall()

        db_msgs: list[dict[str, Any]] = []
        for r in reversed(rows):
            try:
                tcalls = json.loads(r["tool_calls_json"] or "[]")
            except json.JSONDecodeError:
                tcalls = []
            src_app = str(r["source_client_app"] or "")
            src_mid = str(r["source_model_id"] or "")
            src_cid = str(r["source_conversation_id"] or "")
            src_ver = bool(int(r["source_verified"] or 0))
            tgt_mid = str(r["target_model_id"] or "")
            tgt_cid = str(r["target_conversation_id"] or "")
            d_status = str(r["target_delivery_status"] or r["delivery_status"] or "")
            db_msgs.append(
                {
                    "seq": r["seq"],
                    "message_id": r["message_id"],
                    "session_id": r["session_id"],
                    "conversation_id": r["conversation_id"],
                    "role": r["role"],
                    "sender": r["sender"],
                    "content": r["content"],
                    "progress_summary": r["progress_summary"] if show_summary else "",
                    "tool_calls": tcalls,
                    "delivery_status": d_status,
                    "delivery_label": delivery_status_label(d_status),
                    "lease_id": r["lease_id"],
                    "delivery_attempts": r["delivery_attempts"],
                    "acked_at": r["target_acked_at"] or r["acked_at"],
                    "source_client_app": src_app,
                    "source_model_id": src_mid,
                    "source_conversation_id": src_cid,
                    "source_verified": src_ver,
                    "reply_to_message_id": str(r["reply_to_message_id"] or ""),
                    "reply_target": self._build_reply_target(
                        source_client_app=src_app,
                        source_model_id=src_mid,
                        source_conversation_id=src_cid,
                        source_verified=src_ver,
                    ),
                    "target_model_id": tgt_mid,
                    "target_conversation_id": tgt_cid,
                    "target_recipient": self._build_recipient_summary(tgt_mid, tgt_cid),
                    "created_at": r["created_at"],
                }
            )

        for m in mirrored:
            m.setdefault("delivery_label", delivery_status_label(str(m.get("delivery_status") or "MIRRORED")))

        if mirrored:
            mirrored_texts = {m["content"].strip()[:120] for m in mirrored if m["role"] == "user" and m["content"]}
            pending_db = [
                m for m in db_msgs
                if not (m["role"] == "user" and m["content"].strip()[:120] in mirrored_texts)
            ]
            combined = mirrored + pending_db
        else:
            combined = db_msgs

        if not last_updated and combined:
            last_updated = str(combined[-1].get("created_at") or "")
        return {
            "model_id": model_id,
            "client_app": client_app,
            "read_only": prof.get("status") == "PAUSED",
            "show_progress_summary": show_summary,
            "event_source": event_source,
            "last_updated": last_updated,
            "decompression_missing": decompression_missing,
            "decompression_notice": decompression_notice,
            "conversation_id": resolved_conv,
            "messages": combined[-limit:],
        }

    def create_antigravity_session(
        self,
        *,
        model_id: str,
        prompt: str,
        title: str = "",
    ) -> dict[str, Any]:
        prof = self._require_profile(model_id)
        self._assert_not_paused(prof)
        if prof.get("client_app") != "antigravity":
            raise EngineError(400, "UNSUPPORTED", f"{model_id} 不属于 Antigravity 客户端通道")

        agy_model = str(prof.get("agentapi_model") or "pro")
        created = self.agy.new_conversation(
            prompt,
            model=agy_model,
            title=title or f"MeowAI · {prof.get('display_name', model_id)}",
        )
        conv_id = created["conversation_id"]
        now_iso = _utc_now_iso()
        # Automatically register Owner-initiated new session into cockpit_selected_sessions
        with self.engine._lock:
            self.engine._conn.execute(
                """
                INSERT OR REPLACE INTO cockpit_selected_sessions(
                    conversation_id, model_id, client_app, title, selected_by, created_at
                ) VALUES (?, ?, 'antigravity', ?, 'owner', ?)
                """,
                (conv_id, model_id, (title or prompt[:48]), now_iso),
            )
            self.engine._conn.commit()
        self._insert_message(
            model_id=model_id,
            session_id=conv_id,
            conversation_id=conv_id,
            role="user",
            sender="你",
            content=prompt,
            delivery_status="SENT",
            created_at=now_iso,
        )
        self._upsert_presence(
            model_id=model_id,
            client_app="antigravity",
            channel_type="agentapi",
            live_status="ACTIVE",
            activity=f"已新建 Antigravity 会话：{prompt[:40]}",
            active_conversation_id=conv_id,
        )
        return {
            "model_id": model_id,
            "conversation_id": conv_id,
            "delivery_status": "SENT",
            "delivery_label": delivery_status_label("SENT"),
        }

    def send_message(
        self,
        *,
        model_id: str,
        content: str,
        conversation_id: str = "",
        session_id: str = "",
        source_model_id: str = "",
        source_conversation_id: str = "",
        sender: str = "",
        reply_to_message_id: str = "",
    ) -> dict[str, Any]:
        text = content.strip()
        if not text:
            raise EngineError(422, "INVALID_REQUEST", "消息内容不能为空")
        prof = self._require_profile(model_id)
        self._assert_not_paused(prof)

        src_app = ""
        src_mid = ""
        src_cid = ""
        src_verified = False
        src_display = ""
        if source_model_id.strip() or source_conversation_id.strip():
            if not (source_model_id.strip() and source_conversation_id.strip()):
                raise EngineError(422, "INVALID_REQUEST", "source_model_id 与 source_conversation_id 必须同时提供")
            verified_src = self._verify_source_session(source_model_id, source_conversation_id)
            src_app = verified_src["source_client_app"]
            src_mid = verified_src["source_model_id"]
            src_cid = verified_src["source_conversation_id"]
            src_verified = True
            src_display = verified_src["display_name"]

        resolved_sender = sender.strip() or src_display or "你"
        client_app = prof.get("client_app") or "mcp"
        conv_id = conversation_id.strip()

        if client_app == "antigravity":
            if not conv_id:
                return self.create_antigravity_session(model_id=model_id, prompt=text)
            if not self._is_session_selected(conv_id, model_id):
                raise EngineError(
                    403,
                    "SESSION_NOT_SELECTED",
                    f"会话 {conv_id} 未被 Owner 选定，请先绑定后再发送",
                    extra={
                        "suggested_bind": {
                            "client_app": client_app,
                            "model_id": model_id,
                            "display_name": prof.get("display_name") or model_id,
                            "conversation_id": conv_id,
                            "can_bind_local": self.reader.exists(conv_id),
                        }
                    },
                )
            self.agy.send_message(
                conv_id,
                text,
                title=f"MeowAI · {prof.get('display_name', model_id)}",
                as_user=False,
            )
            rec = self._insert_message(
                model_id=model_id,
                session_id=conv_id,
                conversation_id=conv_id,
                role="user",
                sender=resolved_sender,
                content=text,
                delivery_status="SENT",
                source_client_app=src_app,
                source_model_id=src_mid,
                source_conversation_id=src_cid,
                source_verified=src_verified,
                reply_to_message_id=reply_to_message_id.strip(),
            )
            self._upsert_presence(
                model_id=model_id,
                client_app="antigravity",
                channel_type="agentapi",
                live_status="ACTIVE",
                activity=f"已发往 Antigravity：{text[:42]}",
                active_conversation_id=conv_id,
            )
            return rec

        # ChatGPT / DeepSeek Harness -> require bound target session (explicit or active binding)
        target_session = session_id.strip() or conv_id
        if not target_session:
            bindings = [b for b in self.list_mcp_bindings() if b["model_id"] == model_id and b["status"] == "ACTIVE"]
            if bindings:
                target_session = bindings[0]["session_id"]
        if not target_session:
            raise EngineError(409, "NO_BOUND_MCP_SESSION", f"{prof.get('display_name', model_id)} 尚未绑定 MCP 会话，请先签发绑定凭据")

        return self._insert_message(
            model_id=model_id,
            session_id=target_session,
            conversation_id=target_session,
            role="user",
            sender=resolved_sender,
            content=text,
            delivery_status="QUEUED",
            source_client_app=src_app,
            source_model_id=src_mid,
            source_conversation_id=src_cid,
            source_verified=src_verified,
            reply_to_message_id=reply_to_message_id.strip(),
        )

    def reply_to_source(
        self,
        *,
        reply_to_message_id: str,
        content: str,
        binding: dict[str, Any] | None = None,
        sender: str = "",
        client_app: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Route a reply directly back to the server-verified source session of an inbox message."""
        if binding is not None:
            self._check_binding_scope(binding, client_app=client_app, model_id=model_id, session_id=session_id)
        text = content.strip()
        if not text:
            raise EngineError(422, "INVALID_REQUEST", "回复内容不能为空")
        orig_id = reply_to_message_id.strip()
        if not orig_id:
            raise EngineError(422, "INVALID_REQUEST", "缺少 reply_to_message_id")

        with self.engine._lock:
            orig = self.engine._conn.execute(
                "SELECT * FROM cockpit_messages WHERE message_id=?",
                (orig_id,),
            ).fetchone()
        if orig is None:
            raise EngineError(404, "MESSAGE_NOT_FOUND", f"未找到待回复消息：{orig_id}")
        if binding is not None and (orig["model_id"] != binding["model_id"] or orig["session_id"] != binding["session_id"]):
            raise EngineError(403, "CREDENTIAL_SCOPE_MISMATCH", "该消息不属于当前绑定的客户端与会话，拒绝回复")

        src_verified = bool(int(orig["source_verified"] or 0))
        target_model_id = str(orig["source_model_id"] or "").strip()
        target_conv_id = str(orig["source_conversation_id"] or "").strip()
        if not src_verified or not target_model_id or not target_conv_id:
            raise EngineError(
                409,
                "NO_VERIFIED_SOURCE_SESSION",
                "该消息没有经服务端验证的来源会话引用，无法自动回复原会话",
            )

        target_prof = self._require_profile(target_model_id)
        self._assert_not_paused(target_prof)
        target_app = target_prof.get("client_app") or "mcp"
        if not self._is_target_session_bound(target_model_id, target_conv_id):
            raise EngineError(
                409,
                "TARGET_SESSION_NOT_BOUND",
                f"原会话 {target_prof.get('display_name', target_model_id)}（{target_conv_id[:12]}）尚未绑定，请先绑定后再回复",
                extra={
                    "suggested_bind": {
                        "client_app": target_app,
                        "model_id": target_model_id,
                        "display_name": target_prof.get("display_name") or target_model_id,
                        "conversation_id": target_conv_id,
                        "can_bind_local": target_app == "antigravity" and self.reader.exists(target_conv_id),
                    }
                },
            )

        if binding is not None:
            replier_app = binding["client_app"]
            replier_mid = binding["model_id"]
            replier_cid = binding["session_id"]
            replier_verified = True
            replier_prof = self._profile_map().get(replier_mid)
            resolved_sender = sender.strip() or (replier_prof.get("display_name") if replier_prof else None) or replier_mid
        else:
            replier_mid = str(orig["model_id"] or "").strip()
            replier_cid = str(orig["session_id"] or orig["conversation_id"] or "").strip()
            replier_prof = self._profile_map().get(replier_mid)
            replier_app = (replier_prof.get("client_app") if replier_prof else "") or "mcp"
            replier_verified = bool(replier_mid and replier_cid and self._is_target_session_bound(replier_mid, replier_cid))
            resolved_sender = sender.strip() or (replier_prof.get("display_name") if replier_prof else None) or "你"

        if target_app == "antigravity":
            self.agy.send_message(
                target_conv_id,
                text,
                title=f"MeowAI · {resolved_sender} 回复",
                as_user=False,
            )
            target_msg = self._insert_message(
                model_id=target_model_id,
                session_id=target_conv_id,
                conversation_id=target_conv_id,
                role="user",
                sender=resolved_sender,
                content=text,
                delivery_status="SENT",
                source_client_app=replier_app if replier_verified else "",
                source_model_id=replier_mid if replier_verified else "",
                source_conversation_id=replier_cid if replier_verified else "",
                source_verified=replier_verified,
                reply_to_message_id=orig_id,
            )
            self._upsert_presence(
                model_id=target_model_id,
                client_app="antigravity",
                channel_type="agentapi",
                live_status="ACTIVE",
                activity=f"收到 {resolved_sender} 回复：{text[:36]}",
                active_conversation_id=target_conv_id,
            )
        with self.engine._lock, self.engine._conn:
            self.engine._conn.execute("BEGIN IMMEDIATE")
            if target_app != "antigravity":
                target_msg = self._insert_message(
                    model_id=target_model_id,
                    session_id=target_conv_id,
                    conversation_id=target_conv_id,
                    role="user",
                    sender=resolved_sender,
                    content=text,
                    delivery_status="QUEUED",
                    source_client_app=replier_app if replier_verified else "",
                    source_model_id=replier_mid if replier_verified else "",
                    source_conversation_id=replier_cid if replier_verified else "",
                    source_verified=replier_verified,
                    reply_to_message_id=orig_id,
                    commit=False,
                )
            outbound_record = self._insert_message(
                model_id=str(orig["model_id"]),
                session_id=str(orig["session_id"] or orig["conversation_id"] or ""),
                conversation_id=str(orig["conversation_id"] or orig["session_id"] or ""),
                role="assistant",
                sender=resolved_sender,
                content=text,
                delivery_status=target_msg["delivery_status"],
                reply_to_message_id=orig_id,
                target_model_id=target_model_id,
                target_conversation_id=target_conv_id,
                target_message_id=target_msg["message_id"],
                commit=False,
            )
        if binding is not None:
            self._upsert_presence(
                model_id=binding["model_id"],
                client_app=binding["client_app"],
                live_status="IDLE",
                activity=f"已回复 {target_prof.get('display_name', target_model_id)}（{target_conv_id[:8]}）",
                active_conversation_id=binding["session_id"],
            )
        recipient = {
            "client_app": target_app,
            "model_id": target_model_id,
            "display_name": target_prof.get("display_name") or target_model_id,
            "conversation_id": target_conv_id,
        }
        return {
            "reply_to_message_id": orig_id,
            "recipient": recipient,
            "delivery_status": target_msg["delivery_status"],
            "delivery_label": target_msg["delivery_label"],
            "target_message": target_msg,
            "outbound_record": outbound_record,
        }

    def _insert_message(
        self,
        *,
        model_id: str,
        session_id: str,
        conversation_id: str,
        role: str,
        sender: str,
        content: str,
        progress_summary: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        delivery_status: str = "QUEUED",
        source_client_app: str = "",
        source_model_id: str = "",
        source_conversation_id: str = "",
        source_verified: bool = False,
        reply_to_message_id: str = "",
        target_model_id: str = "",
        target_conversation_id: str = "",
        target_message_id: str | None = None,
        created_at: str | None = None,
        commit: bool = True,
    ) -> dict[str, Any]:
        mid = uuid4().hex
        now_iso = created_at or _utc_now_iso()
        tc_json = json.dumps(tool_calls or [], ensure_ascii=False)
        redacted = _redact(content, 12000)
        redacted_summary = _redact(progress_summary.strip(), 400) if progress_summary else ""
        src_flag = 1 if (source_verified and source_model_id and source_conversation_id) else 0
        with self.engine._lock:
            cur = self.engine._conn.execute(
                """
                INSERT INTO cockpit_messages(
                    message_id, model_id, session_id, conversation_id, role, sender, content,
                    progress_summary, tool_calls_json, delivery_status,
                    source_client_app, source_model_id, source_conversation_id, source_verified,
                    reply_to_message_id, target_model_id, target_conversation_id, created_at, target_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    model_id,
                    session_id,
                    conversation_id,
                    role,
                    sender,
                    redacted,
                    redacted_summary,
                    tc_json,
                    delivery_status,
                    source_client_app,
                    source_model_id,
                    source_conversation_id,
                    src_flag,
                    reply_to_message_id,
                    target_model_id,
                    target_conversation_id,
                    now_iso,
                    target_message_id,
                ),
            )
            seq = int(cur.lastrowid)
            if commit:
                self.engine._conn.commit()
        return {
            "seq": seq,
            "message_id": mid,
            "model_id": model_id,
            "session_id": session_id,
            "conversation_id": conversation_id,
            "role": role,
            "sender": sender,
            "content": redacted,
            "progress_summary": redacted_summary,
            "tool_calls": tool_calls or [],
            "delivery_status": delivery_status,
            "delivery_label": delivery_status_label(delivery_status),
            "lease_id": None,
            "delivery_attempts": 0,
            "acked_at": None,
            "source_client_app": source_client_app,
            "source_model_id": source_model_id,
            "source_conversation_id": source_conversation_id,
            "source_verified": bool(src_flag),
            "reply_to_message_id": reply_to_message_id,
            "reply_target": self._build_reply_target(
                source_client_app=source_client_app,
                source_model_id=source_model_id,
                source_conversation_id=source_conversation_id,
                source_verified=bool(src_flag),
            ),
            "target_model_id": target_model_id,
            "target_conversation_id": target_conversation_id,
            "target_recipient": self._build_recipient_summary(target_model_id, target_conversation_id),
            "created_at": now_iso,
        }

    def _upsert_presence(
        self,
        *,
        model_id: str,
        client_app: str,
        live_status: str = "IDLE",
        activity: str = "",
        active_conversation_id: str = "",
        observed_model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        channel_type: str = "mcp",
    ) -> dict[str, Any]:
        now = float(self._clock())
        now_iso = _utc_now_iso()
        with self.engine._lock:
            self.engine._conn.execute(
                """
                INSERT INTO cockpit_presence(
                    model_id, client_app, channel_type, live_status, activity,
                    active_conversation_id, observed_model, input_tokens, output_tokens,
                    last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_id) DO UPDATE SET
                    client_app=excluded.client_app,
                    channel_type=excluded.channel_type,
                    live_status=excluded.live_status,
                    activity=excluded.activity,
                    active_conversation_id=CASE
                        WHEN excluded.active_conversation_id <> '' THEN excluded.active_conversation_id
                        ELSE cockpit_presence.active_conversation_id
                    END,
                    observed_model=COALESCE(excluded.observed_model, cockpit_presence.observed_model),
                    input_tokens=CASE WHEN excluded.input_tokens > 0 THEN excluded.input_tokens ELSE cockpit_presence.input_tokens END,
                    output_tokens=CASE WHEN excluded.output_tokens > 0 THEN excluded.output_tokens ELSE cockpit_presence.output_tokens END,
                    last_seen_at=excluded.last_seen_at,
                    updated_at=excluded.updated_at
                """,
                (
                    model_id,
                    client_app,
                    channel_type,
                    live_status,
                    activity[:240],
                    active_conversation_id[:128],
                    observed_model,
                    max(0, int(input_tokens)),
                    max(0, int(output_tokens)),
                    now,
                    now_iso,
                ),
            )
            self.engine._conn.commit()
        return {
            "model_id": model_id,
            "client_app": client_app,
            "live_status": live_status,
            "activity": activity[:240],
            "updated_at": now_iso,
        }

    # --- Scoped MCP Operations (Enforced by Bound Credential) ---

    def mcp_heartbeat(
        self,
        *,
        binding: dict[str, Any],
        live_status: str = "IDLE",
        activity: str = "",
        observed_model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        client_app: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        self._check_binding_scope(binding, client_app=client_app, model_id=model_id, session_id=session_id)
        return self._upsert_presence(
            model_id=binding["model_id"],
            client_app=binding["client_app"],
            live_status=live_status,
            activity=activity,
            active_conversation_id=binding["session_id"],
            observed_model=observed_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            channel_type="mcp",
        )

    def mcp_poll_inbox(
        self,
        *,
        binding: dict[str, Any],
        limit: int = 10,
        lease_seconds: float = 30.0,
        message_ids: list[str] | None = None,
        client_app: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Lease pending or expired/re-fetched messages to the bound session (never marks DELIVERED)."""
        self._check_binding_scope(binding, client_app=client_app, model_id=model_id, session_id=session_id)
        now = float(self._clock())
        lease_exp = now + max(1.0, min(float(lease_seconds), 600.0))
        mid = binding["model_id"]
        sid = binding["session_id"]

        with self.engine._lock:
            if message_ids:
                cleaned_ids = [m.strip() for m in message_ids if isinstance(m, str) and m.strip()][:50]
                if not cleaned_ids:
                    rows = []
                else:
                    placeholders = ",".join("?" for _ in cleaned_ids)
                    rows = self.engine._conn.execute(
                        f"""
                        SELECT * FROM cockpit_messages
                        WHERE model_id=? AND session_id=? AND role='user'
                          AND delivery_status IN ('QUEUED', 'LEASED')
                          AND message_id IN ({placeholders})
                        ORDER BY seq ASC
                        """,
                        (mid, sid, *cleaned_ids),
                    ).fetchall()
            else:
                rows = self.engine._conn.execute(
                    """
                    SELECT * FROM cockpit_messages
                    WHERE model_id=? AND session_id=? AND role='user'
                      AND (
                          delivery_status='QUEUED'
                          OR (delivery_status='LEASED' AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                      )
                    ORDER BY seq ASC LIMIT ?
                    """,
                    (mid, sid, now, max(1, min(limit, 50))),
                ).fetchall()

            leased_out: list[dict[str, Any]] = []
            for r in rows:
                new_lease_id = f"lease-{uuid4().hex[:16]}"
                attempts = int(r["delivery_attempts"] or 0) + 1
                self.engine._conn.execute(
                    """
                    UPDATE cockpit_messages
                    SET delivery_status='LEASED',
                        lease_id=?,
                        leased_by_session=?,
                        lease_expires_at=?,
                        delivery_attempts=?
                    WHERE message_id=?
                    """,
                    (new_lease_id, sid, lease_exp, attempts, r["message_id"]),
                )
                src_app = str(r["source_client_app"] or "")
                src_mid = str(r["source_model_id"] or "")
                src_cid = str(r["source_conversation_id"] or "")
                src_ver = bool(int(r["source_verified"] or 0))
                leased_out.append(
                    {
                        "seq": r["seq"],
                        "message_id": r["message_id"],
                        "session_id": r["session_id"],
                        "conversation_id": r["conversation_id"],
                        "sender": r["sender"],
                        "content": r["content"],
                        "delivery_status": "LEASED",
                        "delivery_label": delivery_status_label("LEASED"),
                        "lease_id": new_lease_id,
                        "lease_expires_at": lease_exp,
                        "delivery_attempts": attempts,
                        "source_client_app": src_app,
                        "source_model_id": src_mid,
                        "source_conversation_id": src_cid,
                        "source_verified": src_ver,
                        "reply_to_message_id": str(r["reply_to_message_id"] or ""),
                        "reply_target": self._build_reply_target(
                            source_client_app=src_app,
                            source_model_id=src_mid,
                            source_conversation_id=src_cid,
                            source_verified=src_ver,
                        ),
                        "created_at": r["created_at"],
                    }
                )
            if leased_out:
                self.engine._conn.commit()

        self._upsert_presence(
            model_id=mid,
            client_app=binding["client_app"],
            live_status="ACTIVE" if leased_out else "IDLE",
            activity=f"已租约领取 {len(leased_out)} 条指令（待确认）" if leased_out else "MCP 在线待命",
            active_conversation_id=sid,
        )
        return {"model_id": mid, "session_id": sid, "messages": leased_out}

    def mcp_ack_message(
        self,
        *,
        binding: dict[str, Any],
        message_id: str,
        lease_id: str,
        client_app: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Confirm delivery of a leased message -> transitions LEASED to DELIVERED."""
        self._check_binding_scope(binding, client_app=client_app, model_id=model_id, session_id=session_id)
        mid = binding["model_id"]
        sid = binding["session_id"]
        now_iso = _utc_now_iso()

        with self.engine._lock:
            row = self.engine._conn.execute(
                "SELECT * FROM cockpit_messages WHERE message_id=?",
                (message_id.strip(),),
            ).fetchone()
            if row is None:
                raise EngineError(404, "MESSAGE_NOT_FOUND", f"message not found: {message_id}")
            if row["model_id"] != mid or row["session_id"] != sid:
                raise EngineError(403, "CREDENTIAL_SCOPE_MISMATCH", "消息不属于当前绑定的客户端与会话")
            if row["delivery_status"] == "DELIVERED":
                return {
                    "message_id": row["message_id"],
                    "delivery_status": "DELIVERED",
                    "delivery_label": delivery_status_label("DELIVERED"),
                    "acked_at": row["acked_at"],
                    "idempotent": True,
                }
            if row["delivery_status"] != "LEASED" or row["leased_by_session"] != sid:
                raise EngineError(409, "INVALID_LEASE", "消息当前未处于该会话的有效租约状态")
            if not row["lease_id"] or not secrets.compare_digest(str(row["lease_id"]), lease_id.strip()):
                raise EngineError(409, "LEASE_MISMATCH", "lease_id 不匹配，可能已被重取生成新租约")

            self.engine._conn.execute(
                "UPDATE cockpit_messages SET delivery_status='DELIVERED', acked_at=? WHERE message_id=?",
                (now_iso, row["message_id"]),
            )
            self.engine._conn.commit()

        self._upsert_presence(
            model_id=mid,
            client_app=binding["client_app"],
            live_status="ACTIVE",
            activity=f"已确认送达消息 {message_id[:8]}",
            active_conversation_id=sid,
        )
        return {
            "message_id": message_id.strip(),
            "delivery_status": "DELIVERED",
            "delivery_label": delivery_status_label("DELIVERED"),
            "acked_at": now_iso,
            "idempotent": False,
        }

    def mcp_push_message(
        self,
        *,
        binding: dict[str, Any],
        role: str = "assistant",
        content: str = "",
        progress_summary: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        sender: str = "",
        client_app: str | None = None,
        model_id: str | None = None,
        session_id: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> dict[str, Any]:
        """Store ONLY visible replies / explicit 1-2 sentence progress summary / public tool events / usage (NO raw thinking)."""
        self._check_binding_scope(binding, client_app=client_app, model_id=model_id, session_id=session_id)
        if role not in ("assistant", "tool", "system"):
            raise EngineError(422, "INVALID_REQUEST", f"invalid MCP push role: {role}")
        mid = binding["model_id"]
        sid = binding["session_id"]
        rec = self._insert_message(
            model_id=mid,
            session_id=sid,
            conversation_id=sid,
            role=role,
            sender=sender or mid,
            content=content,
            progress_summary=progress_summary,
            tool_calls=tool_calls,
            delivery_status="MIRRORED",
        )
        self._upsert_presence(
            model_id=mid,
            client_app=binding["client_app"],
            live_status="ACTIVE" if role == "tool" else "IDLE",
            activity=(progress_summary or content or "已回传公开摘要")[:80],
            active_conversation_id=sid,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        return rec

    def build_mcp_configs(self, *, port: int = 8770) -> dict[str, Any]:
        py_bin = sys.executable or "python"
        repo_root = str(Path(__file__).resolve().parents[2])

        def _entry(client: str, default_model: str, session_placeholder: str) -> dict[str, Any]:
            return {
                "command": py_bin,
                "args": [
                    "-m",
                    "meowteam.v1.mcp_v1",
                    "--client",
                    client,
                    "--model",
                    default_model,
                    "--session-id",
                    session_placeholder,
                    "--port",
                    str(port),
                ],
                "env": {
                    "PYTHONPATH": repo_root,
                    "MEOW_COCKPIT_TOKEN": "<填入为该客户端+会话单独签发的绑定凭据，绝不写入 Git>",
                },
            }

        return {
            "antigravity": {
                "title": "Antigravity（Gemini Neon / Hydrogen + 内置 Claude 只读）",
                "note": (
                    "仅镜像 Owner 显式选定的会话、可见消息、可选进展摘要、公开工具事件与用量（不采集原始 thinking）。"
                    "请仅按具体工具授权以下 4 项通信工具，不要使用 mcp(meowai-antigravity/*) 通配符；若仍弹窗，会话舱将显示「等待授权」并保留原派单与租约。"
                ),
                "recommended_permissions": {
                    "mcp(meowai-antigravity/cockpit_heartbeat)": "allow",
                    "mcp(meowai-antigravity/cockpit_poll_inbox)": "allow",
                    "mcp(meowai-antigravity/cockpit_ack_message)": "allow",
                    "mcp(meowai-antigravity/cockpit_push_message)": "allow",
                },
                "mcpServers": {"meowai-antigravity": _entry("antigravity", "gemini-neon", "sess-agy-01")},
            },
            "chatgpt": {
                "title": "ChatGPT 客户端（GPT-6.2 Sol / Astra）",
                "note": "先在工作台签发绑定到 (chatgpt, gpt-6.2-sol, session_id) 的独立凭据，拉取消息先租约后确认送达。",
                "mcpServers": {"meowai-chatgpt": _entry("chatgpt", "gpt-6.2-sol", "sess-chatgpt-01")},
            },
            "deepseek_harness": {
                "title": "DeepSeek Harness（DeepSeek V4.1 Flash）",
                "note": "使用绑定凭据接入，支持租约拉取、客户端显式 ack 与断线后按原 message_id 重取。",
                "mcpServers": {"meowai-deepseek": _entry("deepseek_harness", "deepseek-v4.1-flash-1017", "sess-deepseek-01")},
            },
        }
