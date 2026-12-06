"""MeowAI Live Model Cockpit (Phase 2A).

Provides a unified, honest multi-model interaction cockpit on 8770:
- Antigravity channel (Gemini Neon / Hydrogen / Carbon + Antigravity built-in Claude):
  Read-only real-time mirror of local `transcript.jsonl` logs (real model IDs, token counts,
  thinking blocks, tool calls, replies) + direct outbound dispatch via `agentapi`.
- ChatGPT & DeepSeek Harness (and any MCP client):
  Role-bound MCP heartbeat, live message/tool push, and interactive inbox polling backed by
  `cockpit_presence` & `cockpit_messages` in the single V1 SQLite DB.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Protocol
from uuid import uuid4

from .engine import EngineError, V1ControlEngine
from .neon_bridge import RealAgentApiClient

_SAFE_CONV_ID = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_SECRET_RE = re.compile(r"(Bearer\s+[A-Za-z0-9._~+/=-]{8,}|X-Session-Token:\s*\S+|s1\d{2}-[a-z]+-[0-9a-f]{12,})", re.I)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _redact(text: str, limit: int = 8000) -> str:
    cleaned = _SECRET_RE.sub("[REDACTED]", text or "")
    if len(cleaned) > limit:
        return cleaned[:limit] + "\n…（已截断展示）"
    return cleaned


def _extract_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = _USER_REQ_RE.search(raw)
    if m:
        return _redact(m.group(1).strip(), 4000)
    # Hide internal context summaries / system notices cleanly
    if raw.lstrip().startswith("<CONTEXT_SUMMARY>") or raw.lstrip().startswith("<SYSTEM_MESSAGE>"):
        return ""
    return _redact(raw.strip(), 4000)


def infer_profile_from_observed_model(observed_model: str | None) -> str | None:
    low = (observed_model or "").strip().lower()
    if not low:
        return None
    if "neon" in low:
        return "gemini-neon"
    if "hydrogen" in low or "hydrygon" in low or "flash" in low and "gemini" in low:
        return "gemini-hydrogen"
    if "carbon" in low:
        return "gemini-carbon"
    if "claude" in low and "opus" in low:
        return "claude-opus-5.5"
    if "claude" in low:
        return "claude-sonnet-5.5"
    if "deepseek" in low:
        return "deepseek-v4.1-flash-1017"
    if "astra" in low:
        return "gpt-6.2-astra"
    if "luna" in low:
        return "gpt-6-luna"
    if "sol" in low or "gpt" in low or "codex" in low:
        return "gpt-6.2-sol"
    return None


def default_antigravity_brain_dir() -> Path:
    env = os.environ.get("MEOW_AGY_BRAIN_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "antigravity" / "brain"


class AntigravityTranscriptReader:
    """Strictly read-only scanner for local Antigravity `transcript.jsonl` conversation logs."""

    def __init__(self, brain_dir: Path | str | None = None, *, active_window_seconds: float = 45.0) -> None:
        self.brain_dir = Path(brain_dir) if brain_dir is not None else default_antigravity_brain_dir()
        self.active_window_seconds = float(active_window_seconds)

    def _safe_transcript_path(self, conversation_id: str) -> Path | None:
        cid = (conversation_id or "").strip()
        if not _SAFE_CONV_ID.fullmatch(cid) or cid in (".", ".."):
            return None
        root = self.brain_dir.resolve()
        candidate = (root / cid / ".system_generated" / "logs" / "transcript.jsonl").resolve()
        if root not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None

    def list_conversations(self, *, limit: int = 20, now: float | None = None) -> list[dict[str, Any]]:
        if not self.brain_dir.is_dir():
            return []
        cur_now = float(now if now is not None else time.time())
        entries: list[tuple[float, str, Path]] = []
        try:
            for child in self.brain_dir.iterdir():
                if not child.is_dir() or not _SAFE_CONV_ID.fullmatch(child.name):
                    continue
                tpath = child / ".system_generated" / "logs" / "transcript.jsonl"
                if not tpath.is_file():
                    continue
                try:
                    mtime = tpath.stat().st_mtime
                except OSError:
                    continue
                entries.append((mtime, child.name, tpath))
        except OSError:
            return []

        entries.sort(key=lambda item: item[0], reverse=True)
        out: list[dict[str, Any]] = []
        for mtime, cid, tpath in entries[: max(1, min(limit, 50))]:
            summary = self._summarize_file(cid, tpath, mtime, cur_now)
            if summary is not None:
                out.append(summary)
        return out

    def _summarize_file(self, cid: str, path: Path, mtime: float, now: float) -> dict[str, Any] | None:
        observed_model: str | None = None
        last_status = "IDLE"
        title = ""
        last_preview = ""
        last_at = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")
        total_in = 0
        total_out = 0
        turn_count = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return None

        # Scan tail up to 220 lines for fast live telemetry
        sample = lines[-220:]
        for line in sample:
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
            if rtype == "USER_INPUT":
                txt = _extract_user_text(str(rec.get("content") or ""))
                if txt:
                    turn_count += 1
                    if not title:
                        title = txt.splitlines()[0][:56]
                    last_preview = txt.splitlines()[0][:80]
            elif rtype == "PLANNER_RESPONSE":
                turn_count += 1
                if rec.get("status") == "RUNNING":
                    last_status = "THINKING"
                elif rec.get("tool_calls"):
                    last_status = "RUNNING_TOOL" if (now - mtime) <= self.active_window_seconds else "IDLE"
                content = str(rec.get("content") or "").strip()
                if content:
                    last_preview = _redact(content.splitlines()[0], 80)

        if last_status == "IDLE" and (now - mtime) <= self.active_window_seconds:
            last_status = "ACTIVE"
        matched_profile = infer_profile_from_observed_model(observed_model)
        return {
            "conversation_id": cid,
            "title": title or f"Antigravity 会话 {cid[:8]}",
            "observed_model": observed_model,
            "matched_model_id": matched_profile,
            "live_status": last_status,
            "last_preview": last_preview,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "turn_count": turn_count,
            "updated_at": last_at,
            "mtime": mtime,
        }

    def read_messages(self, conversation_id: str, *, limit: int = 60) -> list[dict[str, Any]]:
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
                txt = _extract_user_text(str(rec.get("content") or ""))
                if not txt:
                    continue
                items.append(
                    {
                        "message_id": f"agy-{conversation_id[:8]}-{step_idx}",
                        "conversation_id": conversation_id,
                        "role": "user",
                        "sender": "你",
                        "content": txt,
                        "thinking": "",
                        "tool_calls": [],
                        "model": None,
                        "tokens": None,
                        "delivery_status": "MIRRORED",
                        "created_at": created_at,
                    }
                )
            elif rtype == "PLANNER_RESPONSE":
                content = _redact(str(rec.get("content") or "").strip(), 8000)
                thinking = _redact(str(rec.get("thinking") or "").strip(), 4000)
                tcalls = []
                for tc in rec.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "tool")
                    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    summary_arg = args.get("toolSummary") or args.get("Path") or args.get("focus") or args.get("query") or ""
                    tcalls.append({"name": tname, "summary": _redact(str(summary_arg).strip('"'), 160)})
                if not content and not thinking and not tcalls:
                    continue
                items.append(
                    {
                        "message_id": f"agy-{conversation_id[:8]}-{step_idx}",
                        "conversation_id": conversation_id,
                        "role": "assistant" if content else "tool",
                        "sender": str(rec.get("model") or "Antigravity"),
                        "content": content,
                        "thinking": thinking,
                        "tool_calls": tcalls,
                        "model": rec.get("model"),
                        "tokens": {
                            "input": rec.get("input_tokens") or 0,
                            "output": rec.get("output_tokens") or 0,
                            "cache_read": rec.get("cache_read_tokens") or 0,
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
    """Extends RealAgentApiClient with `new-conversation` for direct Cockpit creation."""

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
    """Unified multi-model live session cockpit backed by V1ControlEngine's single SQLite DB."""

    def __init__(
        self,
        engine: V1ControlEngine,
        *,
        transcript_reader: AntigravityTranscriptReader | None = None,
        agy_driver: CockpitAgentApiProtocol | None = None,
        clock=None,
    ) -> None:
        self.engine = engine
        self.reader = transcript_reader or AntigravityTranscriptReader()
        self.agy: CockpitAgentApiProtocol = agy_driver or LiveAntigravityDriver()
        self._clock = clock or time.time

    def _profile_map(self) -> dict[str, dict[str, Any]]:
        return {m["model_id"]: dict(m) for m in self.engine.profiles.list_profiles()}

    def _presence_rows(self) -> dict[str, dict[str, Any]]:
        with self.engine._lock:
            rows = self.engine._conn.execute("SELECT * FROM cockpit_presence").fetchall()
        return {str(r["model_id"]): dict(r) for r in rows}

    def state_signature(self) -> str:
        with self.engine._lock:
            msg_row = self.engine._conn.execute("SELECT COALESCE(MAX(seq), 0) AS s, COUNT(*) AS c FROM cockpit_messages").fetchone()
            pres_row = self.engine._conn.execute(
                "SELECT COALESCE(MAX(updated_at), '') AS u, COUNT(*) AS c FROM cockpit_presence"
            ).fetchone()
        convs = self.reader.list_conversations(limit=6, now=self._clock())
        top_mtime = round(convs[0]["mtime"], 1) if convs else 0.0
        return f"{msg_row['s']}:{msg_row['c']}:{pres_row['u']}:{pres_row['c']}:{top_mtime}"

    def list_overview(self) -> dict[str, Any]:
        now = float(self._clock())
        profiles = self.engine.profiles.list_profiles()
        pools = {p["pool_id"]: p for p in self.engine.list_pool_states()}
        presence = self._presence_rows()
        agy_convs = self.reader.list_conversations(limit=20, now=now)

        # Group latest Antigravity conversation per matched profile
        latest_agy_by_model: dict[str, dict[str, Any]] = {}
        for conv in agy_convs:
            mid = conv.get("matched_model_id")
            if mid and mid not in latest_agy_by_model:
                latest_agy_by_model[mid] = conv

        models_out: list[dict[str, Any]] = []
        for prof in profiles:
            mid = prof["model_id"]
            client_app = prof.get("client_app") or (
                "antigravity" if prof.get("provider", "").startswith(("google", "anthropic")) else "mcp"
            )
            pool_info = pools.get(prof["pool"], {})
            pres = presence.get(mid)
            agy = latest_agy_by_model.get(mid)

            mcp_online = bool(pres and (now - float(pres.get("last_seen_at") or 0)) <= 120.0)
            if prof.get("status") == "PAUSED":
                live_status = "PAUSED"
                activity = "订阅池本周已暂停（需显式确认方可唤醒）"
                channel_label = "Antigravity 内置（暂停）" if client_app == "antigravity" else "MCP 插件（暂停）"
            elif client_app == "antigravity" and agy:
                live_status = agy["live_status"]
                activity = agy["last_preview"] or "Antigravity 本机会话已镜像"
                channel_label = "Antigravity 实时镜像"
            elif mcp_online and pres:
                live_status = str(pres.get("live_status") or "IDLE")
                activity = str(pres.get("activity") or "MCP 插件已在线")
                channel_label = "MCP 插件在线"
            elif client_app == "antigravity":
                live_status = "STANDBY"
                activity = "可通过 Antigravity 一键新建或绑定会话"
                channel_label = "Antigravity 直连就绪"
            else:
                live_status = "OFFLINE"
                activity = "等待对应客户端通过 MCP 接入"
                channel_label = "待接入 MCP 插件"

            active_conv = (
                (pres.get("active_conversation_id") if mcp_online and pres and pres.get("active_conversation_id") else "")
                or (agy["conversation_id"] if agy else "")
            )
            models_out.append(
                {
                    "model_id": mid,
                    "display_name": prof.get("display_name") or mid,
                    "client_app": client_app,
                    "pool": prof["pool"],
                    "pool_availability": pool_info.get("effective_availability", "UNKNOWN"),
                    "profile_status": prof["status"],
                    "live_status": live_status,
                    "channel_label": channel_label,
                    "mcp_online": mcp_online,
                    "activity": activity,
                    "active_conversation_id": active_conv,
                    "observed_model": (agy.get("observed_model") if agy else None) or (pres.get("observed_model") if pres else None),
                    "input_tokens": int((agy.get("input_tokens") if agy else 0) or (pres.get("input_tokens") if pres else 0)),
                    "output_tokens": int((agy.get("output_tokens") if agy else 0) or (pres.get("output_tokens") if pres else 0)),
                    "updated_at": (agy.get("updated_at") if agy else None) or (pres.get("updated_at") if pres else None),
                }
            )

        return {
            "models": models_out,
            "antigravity_conversations": agy_convs,
            "mcp_clients": {
                "antigravity": {"connected": any(m["client_app"] == "antigravity" and (m["mcp_online"] or m["active_conversation_id"]) for m in models_out)},
                "chatgpt": {"connected": any(m["client_app"] == "chatgpt" and m["mcp_online"] for m in models_out)},
                "deepseek_harness": {"connected": any(m["client_app"] == "deepseek_harness" and m["mcp_online"] for m in models_out)},
            },
        }

    def get_messages(self, *, model_id: str, conversation_id: str = "", limit: int = 80) -> dict[str, Any]:
        profiles = self._profile_map()
        if model_id not in profiles:
            raise EngineError(404, "MODEL_NOT_FOUND", f"unknown model_id: {model_id}")
        prof = profiles[model_id]
        client_app = prof.get("client_app") or ""

        resolved_conv = conversation_id.strip()
        mirrored: list[dict[str, Any]] = []
        if client_app == "antigravity":
            if not resolved_conv:
                convs = self.reader.list_conversations(limit=15, now=self._clock())
                matched = next((c for c in convs if c.get("matched_model_id") == model_id), None)
                if matched:
                    resolved_conv = matched["conversation_id"]
            if resolved_conv:
                mirrored = self.reader.read_messages(resolved_conv, limit=limit)

        with self.engine._lock:
            if resolved_conv:
                rows = self.engine._conn.execute(
                    "SELECT * FROM cockpit_messages WHERE model_id=? AND (conversation_id=? OR conversation_id='') ORDER BY seq DESC LIMIT ?",
                    (model_id, resolved_conv, limit),
                ).fetchall()
            else:
                rows = self.engine._conn.execute(
                    "SELECT * FROM cockpit_messages WHERE model_id=? ORDER BY seq DESC LIMIT ?",
                    (model_id, limit),
                ).fetchall()

        db_msgs: list[dict[str, Any]] = []
        for r in reversed(rows):
            try:
                tcalls = json.loads(r["tool_calls_json"] or "[]")
            except json.JSONDecodeError:
                tcalls = []
            db_msgs.append(
                {
                    "seq": r["seq"],
                    "message_id": r["message_id"],
                    "conversation_id": r["conversation_id"],
                    "role": r["role"],
                    "sender": r["sender"],
                    "content": r["content"],
                    "thinking": r["thinking"],
                    "tool_calls": tcalls,
                    "delivery_status": r["delivery_status"],
                    "created_at": r["created_at"],
                }
            )

        # Deduplicate Antigravity outbound messages already reflected in mirrored transcript
        if mirrored:
            mirrored_texts = {m["content"].strip()[:120] for m in mirrored if m["role"] == "user" and m["content"]}
            pending_db = [
                m for m in db_msgs
                if not (m["role"] == "user" and m["content"].strip()[:120] in mirrored_texts)
            ]
            combined = mirrored + pending_db
        else:
            combined = db_msgs

        return {
            "model_id": model_id,
            "client_app": client_app,
            "conversation_id": resolved_conv,
            "messages": combined[-limit:],
        }

    def create_antigravity_session(
        self,
        *,
        model_id: str,
        prompt: str,
        title: str = "",
        allow_paused_override: bool = False,
    ) -> dict[str, Any]:
        profiles = self._profile_map()
        if model_id not in profiles:
            raise EngineError(404, "MODEL_NOT_FOUND", f"unknown model_id: {model_id}")
        prof = profiles[model_id]
        if prof.get("client_app") != "antigravity":
            raise EngineError(400, "UNSUPPORTED", f"{model_id} 不属于 Antigravity 客户端通道")
        if prof.get("status") == "PAUSED" and not allow_paused_override:
            raise EngineError(403, "MODEL_PAUSED", f"{prof.get('display_name', model_id)} 当前处于暂停状态，请显式确认后再启动")

        agy_model = str(prof.get("agentapi_model") or "pro")
        created = self.agy.new_conversation(
            prompt,
            model=agy_model,
            title=title or f"MeowAI · {prof.get('display_name', model_id)}",
        )
        conv_id = created["conversation_id"]
        now_iso = _utc_now_iso()
        self._insert_message(
            model_id=model_id,
            conversation_id=conv_id,
            role="user",
            sender="你",
            content=prompt,
            delivery_status="SENT",
            created_at=now_iso,
        )
        self.mcp_heartbeat(
            model_id=model_id,
            client_app="antigravity",
            channel_type="agentapi",
            live_status="ACTIVE",
            activity=f"已新建 Antigravity 会话：{prompt[:40]}",
            active_conversation_id=conv_id,
        )
        return {"model_id": model_id, "conversation_id": conv_id, "delivery_status": "SENT"}

    def send_message(
        self,
        *,
        model_id: str,
        content: str,
        conversation_id: str = "",
        allow_paused_override: bool = False,
    ) -> dict[str, Any]:
        text = content.strip()
        if not text:
            raise EngineError(422, "INVALID_REQUEST", "消息内容不能为空")
        profiles = self._profile_map()
        if model_id not in profiles:
            raise EngineError(404, "MODEL_NOT_FOUND", f"unknown model_id: {model_id}")
        prof = profiles[model_id]
        if prof.get("status") == "PAUSED" and not allow_paused_override:
            raise EngineError(403, "MODEL_PAUSED", f"{prof.get('display_name', model_id)} 当前处于暂停状态，请先勾选确认再发送")

        client_app = prof.get("client_app") or "mcp"
        conv_id = conversation_id.strip()

        if client_app == "antigravity":
            if not conv_id:
                return self.create_antigravity_session(
                    model_id=model_id,
                    prompt=text,
                    allow_paused_override=allow_paused_override,
                )
            self.agy.send_message(
                conv_id,
                text,
                title=f"MeowAI · {prof.get('display_name', model_id)}",
                as_user=False,
            )
            rec = self._insert_message(
                model_id=model_id,
                conversation_id=conv_id,
                role="user",
                sender="你",
                content=text,
                delivery_status="SENT",
            )
            self.mcp_heartbeat(
                model_id=model_id,
                client_app="antigravity",
                channel_type="agentapi",
                live_status="ACTIVE",
                activity=f"已发送至 Antigravity：{text[:42]}",
                active_conversation_id=conv_id,
            )
            return rec

        # ChatGPT / DeepSeek Harness -> queue into MCP inbox for immediate pickup by client MCP
        rec = self._insert_message(
            model_id=model_id,
            conversation_id=conv_id or f"mcp-{client_app}",
            role="user",
            sender="你",
            content=text,
            delivery_status="QUEUED",
        )
        return rec

    def _insert_message(
        self,
        *,
        model_id: str,
        conversation_id: str,
        role: str,
        sender: str,
        content: str,
        thinking: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        delivery_status: str = "QUEUED",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        mid = uuid4().hex
        now_iso = created_at or _utc_now_iso()
        tc_json = json.dumps(tool_calls or [], ensure_ascii=False)
        with self.engine._lock:
            cur = self.engine._conn.execute(
                """
                INSERT INTO cockpit_messages(
                    message_id, model_id, conversation_id, role, sender, content,
                    thinking, tool_calls_json, delivery_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (mid, model_id, conversation_id, role, sender, _redact(content, 12000), _redact(thinking, 6000), tc_json, delivery_status, now_iso),
            )
            seq = int(cur.lastrowid)
            self.engine._conn.commit()
        return {
            "seq": seq,
            "message_id": mid,
            "model_id": model_id,
            "conversation_id": conversation_id,
            "role": role,
            "sender": sender,
            "content": _redact(content, 12000),
            "thinking": _redact(thinking, 6000),
            "tool_calls": tool_calls or [],
            "delivery_status": delivery_status,
            "created_at": now_iso,
        }

    def mcp_heartbeat(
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

    def mcp_push_message(
        self,
        *,
        model_id: str,
        client_app: str,
        role: str = "assistant",
        content: str = "",
        thinking: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        conversation_id: str = "",
        sender: str = "",
    ) -> dict[str, Any]:
        if role not in ("assistant", "tool", "system"):
            raise EngineError(422, "INVALID_REQUEST", f"invalid MCP push role: {role}")
        rec = self._insert_message(
            model_id=model_id,
            conversation_id=conversation_id or f"mcp-{client_app}",
            role=role,
            sender=sender or model_id,
            content=content,
            thinking=thinking,
            tool_calls=tool_calls,
            delivery_status="DELIVERED",
        )
        self.mcp_heartbeat(
            model_id=model_id,
            client_app=client_app,
            live_status="ACTIVE" if role == "tool" else "IDLE",
            activity=(content or thinking or "已回传消息")[:80],
            active_conversation_id=rec["conversation_id"],
        )
        return rec

    def mcp_poll_inbox(self, *, model_id: str, client_app: str, limit: int = 10) -> dict[str, Any]:
        with self.engine._lock:
            rows = self.engine._conn.execute(
                """
                SELECT * FROM cockpit_messages
                WHERE model_id=? AND role='user' AND delivery_status='QUEUED'
                ORDER BY seq ASC LIMIT ?
                """,
                (model_id, max(1, min(limit, 50))),
            ).fetchall()
            ids = [r["message_id"] for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self.engine._conn.execute(
                    f"UPDATE cockpit_messages SET delivery_status='DELIVERED' WHERE message_id IN ({placeholders})",
                    ids,
                )
                self.engine._conn.commit()
        self.mcp_heartbeat(
            model_id=model_id,
            client_app=client_app,
            live_status="ACTIVE" if rows else "IDLE",
            activity=f"已领取 {len(rows)} 条平台指令" if rows else "MCP 在线待命",
        )
        return {
            "model_id": model_id,
            "messages": [
                {
                    "seq": r["seq"],
                    "message_id": r["message_id"],
                    "conversation_id": r["conversation_id"],
                    "content": r["content"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ],
        }

    def build_mcp_configs(self, *, port: int = 8770) -> dict[str, Any]:
        py_bin = sys.executable or "python"
        def _entry(client: str, default_model: str) -> dict[str, Any]:
            return {
                "command": py_bin,
                "args": ["-m", "meowteam.v1.mcp_v1", "--client", client, "--model", default_model, "--port", str(port)],
                "env": {"MEOW_COCKPIT_TOKEN": "<填入本机 Owner 或 Bridge 令牌，绝不提交到 Git>"},
            }

        return {
            "antigravity": {
                "title": "Antigravity（Gemini Neon / Hydrogen + 内置 Claude）",
                "note": "支持 agentapi 直连 + 本地 transcript.jsonl 实时镜像；同时可挂载 MCP 实现双向心跳与任务交付。",
                "mcpServers": {"meowai-antigravity": _entry("antigravity", "gemini-neon")},
            },
            "chatgpt": {
                "title": "ChatGPT / Codex 客户端（GPT-6.2 Sol / Astra）",
                "note": "在 ChatGPT / Codex 的 MCP 设置中添加此服务，即可在 8770 会话舱实时收发对话与同步状态。",
                "mcpServers": {"meowai-chatgpt": _entry("chatgpt", "gpt-6.2-sol")},
            },
            "deepseek_harness": {
                "title": "DeepSeek Harness（DeepSeek V4.1 Flash）",
                "note": "在 DeepSeek Harness 的 MCP 配置中加入此服务，实时同步在线状态、思考过程与任务结果。",
                "mcpServers": {"meowai-deepseek": _entry("deepseek_harness", "deepseek-v4.1-flash-1017")},
            },
        }
