"""Phase 2A hardened acceptance tests covering all three closure gates:
1. Hard server-side PAUSED lock for Claude (zero override fields; selected history read-only).
2. Client+session scoped MCP credentials, two-phase LEASED -> ack -> DELIVERED delivery,
   and disconnect re-fetch by original message_id.
3. Strict data minimization: Owner-selected sessions ONLY (zero auto-scan) and ZERO `thinking`
   collection/storage/exposure.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest

import httpx
from starlette.testclient import TestClient

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.cockpit import (
    AntigravityTranscriptReader,
    CodexTranscriptReader,
    DeepSeekZstdTranscriptReader,
    _SQLiteReaderCursorStore,
    zstd_decompression_available,
)


def _compress_zstd_bytes(payload: bytes) -> bytes:
    try:
        import compression.zstd as _czstd

        return _czstd.compress(payload)
    except ImportError:
        import zstandard as _zstandard

        return _zstandard.ZstdCompressor().compress(payload)


def _compress_zstd_frame(*events: dict) -> bytes:
    payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode("utf-8")
    return _compress_zstd_bytes(payload)

ORIGIN = "http://127.0.0.1:8770"
OWNER_TOKEN = "p2-cockpit-owner-secret-" + "a" * 24


class _FakeAgyDriver:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.created: list[dict] = []

    def send_message(self, conversation_id: str, content: str, *, title: str = "", as_user: bool = False) -> dict:
        rec = {"conversation_id": conversation_id, "content": content, "title": title, "as_user": as_user}
        self.sent.append(rec)
        return {"ok": True}

    def new_conversation(self, prompt: str, *, model: str | None = None, title: str | None = None) -> dict:
        cid = f"11111111-2222-3333-4444-{len(self.created) + 1:012d}"
        self.created.append({"conversation_id": cid, "prompt": prompt, "model": model, "title": title})
        return {"conversation_id": cid}


class CockpitClosureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.brain = self.root / "agy-brain"
        self.brain.mkdir()
        self.codex_dir = self.root / "codex-sessions"
        (self.codex_dir / "2026" / "12" / "06").mkdir(parents=True)
        self.deepseek_dir = self.root / "dsh-sessions"
        (self.deepseek_dir / "ws-alpha").mkdir(parents=True)
        self._seed_codex_rollout(
            "codex-thread-0001",
            model="gpt-6.2-sol",
            user_text="请核对 Codex 只读适配，并忽略 Bearer secret-codex-99999999",
            reply_text="已完成核对，只读适配器仅展示可见消息与工具调用。",
            public_summary="Checking Codex read-only adapter boundaries.",
            encrypted_cot="ENCRYPTED_INTERNAL_COT_MUST_NEVER_LEAK",
        )
        self._seed_codex_rollout(
            "codex-thread-9999",
            model="gpt-6.2-sol",
            user_text="PRIVATE_UNSELECTED_CODEX_CONTENT",
            reply_text="NEVER_AUTO_SCAN_THIS_CODEX_SESSION",
            public_summary="UNSELECTED_SUMMARY",
            encrypted_cot="UNSELECTED_ENCRYPTED_COT",
        )
        self._seed_transcript(
            "aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
            model="gemini-4-neon-high",
            user_text="帮我检查资源筛选测试并忽略 Bearer secret-token-12345678",
            reply_text="已完成检查，9 条离线测试全部通过。",
            thinking_text="PRIVATE_RAW_CHAIN_OF_THOUGHT_MUST_NEVER_APPEAR",
        )
        self._seed_transcript(
            "aaaa1111-bbbb-cccc-dddd-eeeeeeee0002",
            model="claude-sonnet-5.5",
            user_text="历史架构审查",
            reply_text="历史审查已完成，无高危问题。",
            thinking_text="CLAUDE_PRIVATE_THOUGHT_MUST_NOT_LEAK",
        )
        self._seed_transcript(
            "aaaa1111-bbbb-cccc-dddd-eeeeeeee9999",
            model="gemini-4-neon-high",
            user_text="未选定的私人会话内容",
            reply_text="不应该被自动扫描到",
            thinking_text="UNSELECTED_THOUGHT",
        )

        self.neon = build_app(self.root / "n", Config(mode="bridge"), port=8766)
        cm = TestClient(self.neon)
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

        async def disp(req: httpx.Request):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.neon), base_url="http://127.0.0.1:8766"
            ) as c:
                return await c.request(
                    req.method, req.url.raw_path.decode(), headers=dict(req.headers), content=req.content
                )

        self.agy_driver = _FakeAgyDriver()
        self.boot = self.root / "boot"
        self.hub_app = build_hub(
            MOUNTS[:1],
            port=8770,
            transport=httpx.MockTransport(disp),
            bridge_tokens={"neon": self.neon.state.tokens["leader"]},
            state_dir=self.root / "hub",
            bootstrap_dir=self.boot,
            require_default_leader=False,
            owner_token=OWNER_TOKEN,
            cockpit_brain_dir=self.brain,
            cockpit_codex_dir=self.codex_dir,
            cockpit_deepseek_dir=self.deepseek_dir,
            cockpit_agy_driver=self.agy_driver,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _seed_transcript(self, conv_id: str, *, model: str, user_text: str, reply_text: str, thinking_text: str) -> None:
        log_dir = self.brain / conv_id / ".system_generated" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-06T18:00:00Z",
                    "content": f"<USER_REQUEST>\n{user_text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-06T18:00:05Z",
                    "model": model,
                    "input_tokens": 1200,
                    "cache_read_tokens": 800,
                    "output_tokens": 350,
                    "thinking": thinking_text,
                    "tool_calls": [{"name": "read_file", "args": {"toolSummary": "Read filter tests"}}],
                    "content": reply_text,
                },
                ensure_ascii=False,
            ),
        ]
        (log_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _seed_codex_rollout(
        self,
        thread_id: str,
        *,
        model: str,
        user_text: str,
        reply_text: str,
        public_summary: str,
        encrypted_cot: str,
    ) -> None:
        day_dir = self.codex_dir / "2026" / "12" / "06"
        day_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {
                    "timestamp": "2026-12-06T18:10:00Z",
                    "type": "turn_context",
                    "payload": {"model": model},
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "timestamp": "2026-12-06T18:10:01Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": user_text}],
                    },
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "timestamp": "2026-12-06T18:10:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": public_summary}],
                        "encrypted_content": encrypted_cot,
                    },
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "timestamp": "2026-12-06T18:10:03Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "status": "completed",
                    },
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "timestamp": "2026-12-06T18:10:04Z",
                    "type": "token_usage_record",
                    "payload": {"thread_token_usage": {"input_tokens": 2400, "output_tokens": 480}},
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "timestamp": "2026-12-06T18:10:05Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": reply_text}],
                    },
                },
                ensure_ascii=False,
            ),
        ]
        (day_dir / f"rollout-2026-12-06T18-10-00-{thread_id}.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    def _login(self, code: str) -> dict[str, str]:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def _owner_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}

    def _mcp_headers(self, token: str) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {token}"}

    def test_gate1_claude_paused_has_no_override_and_allows_selected_readonly_history(self) -> None:
        sess = self._login("p2-gate1-otp-0001")

        # 1. Attempting to pass allow_paused_override fails StrictModel validation (422)
        r_extra = self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "claude-sonnet-5.5", "content": "try bypass", "allow_paused_override": True},
            headers=sess,
        )
        self.assertEqual(r_extra.status_code, 422)

        # 2. Normal send and new-session on PAUSED Claude unconditionally rejected (403 MODEL_PAUSED)
        r_send = self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "claude-sonnet-5.5", "content": "hello claude"},
            headers=sess,
        )
        self.assertEqual(r_send.status_code, 403)
        self.assertEqual(r_send.json()["code"], "MODEL_PAUSED")

        r_new = self.hub.post(
            "/api/v1/cockpit/sessions/new",
            json={"model_id": "claude-sonnet-5.5", "prompt": "wake up"},
            headers=sess,
        )
        self.assertEqual(r_new.status_code, 403)
        self.assertEqual(r_new.json()["code"], "MODEL_PAUSED")
        self.assertEqual(len(self.agy_driver.created), 0)
        self.assertEqual(len(self.agy_driver.sent), 0)

        # 3. Selecting a historical Claude session allows strictly read-only viewing (with zero thinking)
        sel = self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "claude-sonnet-5.5", "conversation_id": "aaaa1111-bbbb-cccc-dddd-eeeeeeee0002"},
            headers=sess,
        )
        self.assertEqual(sel.status_code, 201)
        hist = self.hub.get(
            "/api/v1/cockpit/messages?model_id=claude-sonnet-5.5&conversation_id=aaaa1111-bbbb-cccc-dddd-eeeeeeee0002",
            headers=sess,
        )
        self.assertEqual(hist.status_code, 200)
        self.assertTrue(hist.json()["read_only"])
        self.assertIn("历史审查已完成", hist.text)
        self.assertNotIn("CLAUDE_PRIVATE_THOUGHT_MUST_NOT_LEAK", hist.text)
        self.assertNotIn('"thinking"', hist.text)

    def test_gate3_selected_sessions_only_and_zero_thinking_collected_or_stored(self) -> None:
        sess = self._login("p2-gate3-otp-0001")

        # 1. Overview MUST NOT auto-scan arbitrary brain conversations
        ov0 = self.hub.get("/api/v1/cockpit/overview", headers=sess)
        self.assertEqual(ov0.status_code, 200)
        self.assertEqual(ov0.json()["selected_sessions"], [])
        self.assertNotIn("未选定的私人会话内容", ov0.text)

        # 2. Reading an unselected conversation is rejected (403 SESSION_NOT_SELECTED)
        unselected = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gemini-neon&conversation_id=aaaa1111-bbbb-cccc-dddd-eeeeeeee9999",
            headers=sess,
        )
        self.assertEqual(unselected.status_code, 403)
        self.assertEqual(unselected.json()["code"], "SESSION_NOT_SELECTED")

        # 3. Path traversal rejected
        reader = AntigravityTranscriptReader(self.brain)
        self.assertEqual(reader.read_visible_messages("../outside"), [])

        # 4. Owner selects ONE session -> mirrors visible messages, tool events, usage, ZERO thinking
        sel = self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "gemini-neon", "conversation_id": "aaaa1111-bbbb-cccc-dddd-eeeeeeee0001"},
            headers=sess,
        )
        self.assertEqual(sel.status_code, 201)

        msgs_res = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gemini-neon&conversation_id=aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
            headers=sess,
        )
        self.assertEqual(msgs_res.status_code, 200)
        body_text = msgs_res.text
        self.assertNotIn("PRIVATE_RAW_CHAIN_OF_THOUGHT_MUST_NEVER_APPEAR", body_text)
        self.assertNotIn('"thinking"', body_text)
        self.assertNotIn("secret-token-12345678", body_text)
        self.assertIn("[REDACTED]", body_text)
        msgs = msgs_res.json()["messages"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["tool_calls"][0]["name"], "read_file")
        self.assertEqual(msgs[1]["usage"]["output_tokens"], 350)

        # 5. Verify DB schema has NO `thinking` column at all
        cols = {
            row["name"]
            for row in self.hub_app.state.v1_engine._conn.execute("PRAGMA table_info(cockpit_messages)").fetchall()
        }
        self.assertNotIn("thinking", cols)

    def test_gate2_scoped_mcp_credentials_lease_ack_and_disconnect_refetch(self) -> None:
        sess = self._login("p2-gate2-otp-0001")

        # 1. Owner issues dedicated client+session scoped bindings for ChatGPT & DeepSeek Harness
        b_gpt = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            json={"client_app": "chatgpt", "model_id": "gpt-6.2-sol", "session_id": "sess-chatgpt-01"},
            headers=self._owner_headers(),
        )
        self.assertEqual(b_gpt.status_code, 201, b_gpt.text)
        tok_gpt = b_gpt.json()["mcp_token"]

        b_ds = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            json={"client_app": "deepseek_harness", "model_id": "deepseek-v4.1-flash-1017", "session_id": "sess-ds-01"},
            headers=self._owner_headers(),
        )
        self.assertEqual(b_ds.status_code, 201, b_ds.text)
        tok_ds = b_ds.json()["mcp_token"]

        # Non-Owner session cannot issue MCP bindings; raw Owner token is NOT a scoped MCP binding token
        self.assertEqual(
            self.hub.post(
                "/api/v1/cockpit/mcp/bindings",
                json={"client_app": "chatgpt", "model_id": "gpt-6.2-sol", "session_id": "sess-bad"},
                headers=sess,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.hub.post("/api/v1/cockpit/mcp/poll", json={}, headers=self._owner_headers()).status_code,
            401,
        )

        # Cross-scope access rejected (ChatGPT credential trying to poll DeepSeek model/session)
        cross = self.hub.post(
            "/api/v1/cockpit/mcp/poll",
            json={"model_id": "deepseek-v4.1-flash-1017", "session_id": "sess-ds-01"},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(cross.status_code, 403)
        self.assertEqual(cross.json()["code"], "CREDENTIAL_SCOPE_MISMATCH")

        # 2. ChatGPT full send -> poll (LEASED) -> ack (DELIVERED) -> push visible reply
        sent_gpt = self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "gpt-6.2-sol", "session_id": "sess-chatgpt-01", "content": "请复核 Phase 2A 收口项"},
            headers=sess,
        )
        self.assertEqual(sent_gpt.status_code, 201)
        gpt_mid = sent_gpt.json()["message_id"]
        self.assertEqual(sent_gpt.json()["delivery_status"], "QUEUED")

        p_gpt = self.hub.post("/api/v1/cockpit/mcp/poll", json={"lease_seconds": 30}, headers=self._mcp_headers(tok_gpt))
        self.assertEqual(p_gpt.status_code, 200)
        leased_gpt = p_gpt.json()["messages"][0]
        self.assertEqual(leased_gpt["message_id"], gpt_mid)
        self.assertEqual(leased_gpt["delivery_status"], "LEASED")
        self.assertTrue(leased_gpt["lease_id"])

        # Before ack, DB status is LEASED (NOT DELIVERED)
        pre_ack = self.hub.get("/api/v1/cockpit/messages?model_id=gpt-6.2-sol", headers=sess).json()["messages"]
        self.assertEqual(pre_ack[0]["delivery_status"], "LEASED")

        # Ack transitions LEASED -> DELIVERED
        ack_gpt = self.hub.post(
            "/api/v1/cockpit/mcp/ack",
            json={"message_id": gpt_mid, "lease_id": leased_gpt["lease_id"]},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(ack_gpt.status_code, 200)
        self.assertEqual(ack_gpt.json()["delivery_status"], "DELIVERED")

        # Push visible reply (no thinking accepted by StrictModel)
        bad_think = self.hub.post(
            "/api/v1/cockpit/mcp/message",
            json={"role": "assistant", "content": "ok", "thinking": "should fail"},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(bad_think.status_code, 422)

        rep_gpt = self.hub.post(
            "/api/v1/cockpit/mcp/message",
            json={"role": "assistant", "content": "三项收口确认通过。", "input_tokens": 100, "output_tokens": 42},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(rep_gpt.status_code, 201)

        # 3. DeepSeek Harness disconnect -> re-fetch by original message_id -> stale lease rejected -> new lease acked
        sent_ds = self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "deepseek-v4.1-flash-1017", "session_id": "sess-ds-01", "content": "断线重取验证任务"},
            headers=sess,
        )
        self.assertEqual(sent_ds.status_code, 201)
        ds_mid = sent_ds.json()["message_id"]

        p_ds1 = self.hub.post("/api/v1/cockpit/mcp/poll", json={"lease_seconds": 30}, headers=self._mcp_headers(tok_ds))
        first_lease = p_ds1.json()["messages"][0]["lease_id"]
        self.assertEqual(p_ds1.json()["messages"][0]["delivery_attempts"], 1)

        # Simulate disconnect without ack -> reconnect & re-fetch by original message_id
        p_ds2 = self.hub.post(
            "/api/v1/cockpit/mcp/poll",
            json={"message_ids": [ds_mid], "lease_seconds": 30},
            headers=self._mcp_headers(tok_ds),
        )
        self.assertEqual(p_ds2.status_code, 200)
        refetched = p_ds2.json()["messages"][0]
        self.assertEqual(refetched["message_id"], ds_mid)
        self.assertEqual(refetched["delivery_attempts"], 2)
        self.assertNotEqual(refetched["lease_id"], first_lease)

        # Old lease_id rejected (409 LEASE_MISMATCH)
        stale_ack = self.hub.post(
            "/api/v1/cockpit/mcp/ack",
            json={"message_id": ds_mid, "lease_id": first_lease},
            headers=self._mcp_headers(tok_ds),
        )
        self.assertEqual(stale_ack.status_code, 409)
        self.assertEqual(stale_ack.json()["code"], "LEASE_MISMATCH")

        # Fresh lease_id ack succeeds -> DELIVERED
        ok_ack = self.hub.post(
            "/api/v1/cockpit/mcp/ack",
            json={"message_id": ds_mid, "lease_id": refetched["lease_id"]},
            headers=self._mcp_headers(tok_ds),
        )
        self.assertEqual(ok_ack.status_code, 200)
        self.assertEqual(ok_ack.json()["delivery_status"], "DELIVERED")

        # UI check: no paused override checkbox, no thinking class, no inline styles
        html = self.hub.get("/").text
        self.assertNotIn("cockpit-paused-confirm", html)
        self.assertNotIn("allow_paused_override", html)
        self.assertNotIn('style="', html)
        self.assertIn("cockpit-progress-toggle", html)

    def test_progress_summary_per_session_opt_in_waiting_approval_and_per_tool_permissions(self) -> None:
        sess = self._login("p2-prog-otp-0001")

        # 1. Antigravity selected session: progress_summary OFF by default, ON per-session without raw thinking
        self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "gemini-neon", "conversation_id": "aaaa1111-bbbb-cccc-dddd-eeeeeeee0001"},
            headers=sess,
        )
        m_off = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gemini-neon&conversation_id=aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
            headers=sess,
        ).json()
        self.assertFalse(m_off["show_progress_summary"])
        self.assertEqual(m_off["messages"][1]["progress_summary"], "")

        tog = self.hub.post(
            "/api/v1/cockpit/sessions/aaaa1111-bbbb-cccc-dddd-eeeeeeee0001/progress-summary",
            json={"model_id": "gemini-neon", "enabled": True},
            headers=sess,
        )
        self.assertEqual(tog.status_code, 200)
        other = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gpt-6.2-sol&conversation_id=aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
            headers=sess,
        )
        self.assertFalse(other.json()["show_progress_summary"])
        mismatch = self.hub.post(
            "/api/v1/cockpit/sessions/aaaa1111-bbbb-cccc-dddd-eeeeeeee0001/progress-summary",
            json={"model_id": "gpt-6.2-sol", "enabled": False},
            headers=sess,
        )
        self.assertEqual(mismatch.status_code, 409)
        m_on = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gemini-neon&conversation_id=aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
            headers=sess,
        )
        self.assertTrue(m_on.json()["show_progress_summary"])
        self.assertIn("Read filter tests", m_on.json()["messages"][1]["progress_summary"])
        self.assertNotIn("PRIVATE_RAW_CHAIN_OF_THOUGHT_MUST_NEVER_APPEAR", m_on.text)

        # 2. MCP model-generated explicit progress_summary + WAITING_APPROVAL keeps lease intact
        b_gpt = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            json={"client_app": "chatgpt", "model_id": "gpt-6.2-sol", "session_id": "sess-prog-01"},
            headers=self._owner_headers(),
        ).json()
        tok = b_gpt["mcp_token"]

        self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "gpt-6.2-sol", "session_id": "sess-prog-01", "content": "check progress"},
            headers=sess,
        )
        polled = self.hub.post("/api/v1/cockpit/mcp/poll", json={"lease_seconds": 60}, headers=self._mcp_headers(tok)).json()
        lease_id = polled["messages"][0]["lease_id"]
        msg_id = polled["messages"][0]["message_id"]

        # Client enters WAITING_APPROVAL -> overview reports WAITING_APPROVAL while lease stays LEASED
        hb = self.hub.post(
            "/api/v1/cockpit/mcp/heartbeat",
            json={"live_status": "WAITING_APPROVAL", "activity": "等待客户端确认工具权限"},
            headers=self._mcp_headers(tok),
        )
        self.assertEqual(hb.status_code, 200)
        ov = self.hub.get("/api/v1/cockpit/overview", headers=sess).json()
        sol = next(m for m in ov["models"] if m["model_id"] == "gpt-6.2-sol")
        self.assertEqual(sol["live_status"], "WAITING_APPROVAL")
        self.assertEqual(sol["active_lease_count"], 1)
        self.assertIsNotNone(sol["active_lease_expires_at"])

        # Lease still valid for ack after approval; once acked active_lease_count drops to 0
        ack = self.hub.post(
            "/api/v1/cockpit/mcp/ack",
            json={"message_id": msg_id, "lease_id": lease_id},
            headers=self._mcp_headers(tok),
        )
        self.assertEqual(ack.status_code, 200)
        ov_after_ack = self.hub.get("/api/v1/cockpit/overview", headers=sess).json()
        sol_after = next(m for m in ov_after_ack["models"] if m["model_id"] == "gpt-6.2-sol")
        self.assertEqual(sol_after["active_lease_count"], 0)

        # Model pushes explicit visible progress_summary (per-session opt-in controls visibility)
        self.hub.post(
            "/api/v1/cockpit/mcp/message",
            json={
                "role": "assistant",
                "content": "检查完成，测试全部通过。",
                "progress_summary": "正在核对过滤测试边界；已确认 11 条离线用例通过；下一步等待 Owner 审阅。",
            },
            headers=self._mcp_headers(tok),
        )
        before_opt = self.hub.get("/api/v1/cockpit/messages?model_id=gpt-6.2-sol&conversation_id=sess-prog-01", headers=sess).json()
        self.assertEqual(before_opt["messages"][-1]["progress_summary"], "")

        self.hub.post(
            "/api/v1/cockpit/sessions/sess-prog-01/progress-summary",
            json={"model_id": "gpt-6.2-sol", "enabled": True},
            headers=sess,
        )
        after_opt = self.hub.get("/api/v1/cockpit/messages?model_id=gpt-6.2-sol&conversation_id=sess-prog-01", headers=sess).json()
        self.assertIn("已确认 11 条离线用例通过", after_opt["messages"][-1]["progress_summary"])

        # 3. MCP config recommends ONLY the 4 per-tool permissions (NEVER wildcard mcp(meowai-antigravity/*))
        cfg = self.hub.get("/api/v1/cockpit/mcp-config", headers=sess).json()
        perms = cfg["antigravity"]["recommended_permissions"]
        self.assertEqual(
            set(perms.keys()),
            {
                "mcp(meowai-antigravity/cockpit_heartbeat)",
                "mcp(meowai-antigravity/cockpit_poll_inbox)",
                "mcp(meowai-antigravity/cockpit_ack_message)",
                "mcp(meowai-antigravity/cockpit_push_message)",
            },
        )
        self.assertNotIn("mcp(meowai-antigravity/*)", perms)

    def test_v2_to_v3_migration_preserves_existing_rows_and_adds_progress_columns(self) -> None:
        import sqlite3
        from meowteam.v1.engine import V1ControlEngine
        from meowteam.v1.migrations import CURRENT_SCHEMA_VERSION, MIGRATIONS

        db_path = self.root / "legacy_v2.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            for ver, name, sql in MIGRATIONS:
                if ver <= 2:
                    conn.executescript(sql)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, '2026-12-06T00:00:00Z')",
                        (ver, name),
                    )
            conn.execute(
                """
                INSERT INTO cockpit_selected_sessions(conversation_id, model_id, client_app, title, selected_by, created_at)
                VALUES ('sess-v2-old', 'gpt-6.2-sol', 'chatgpt', 'old v2 session', 'owner', '2026-12-06T00:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO cockpit_messages(
                    message_id, model_id, session_id, conversation_id, role, sender, content,
                    tool_calls_json, delivery_status, created_at
                ) VALUES (
                    'msg-v2-old-1', 'gpt-6.2-sol', 'sess-v2-old', 'sess-v2-old', 'user', '你',
                    'legacy v2 message preserved', '[]', 'DELIVERED', '2026-12-06T00:00:01Z'
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Upgrading existing v2 DB through V1ControlEngine applies v3, v4 & v5 cleanly and keeps all rows intact
        eng = V1ControlEngine(db_path)
        self.addCleanup(eng.close)
        self.assertEqual(eng.schema_version, CURRENT_SCHEMA_VERSION)
        self.assertIn("target_message_id", {row["name"] for row in eng._conn.execute("PRAGMA table_info(cockpit_messages)")})

        msg_cols = {
            row["name"]
            for row in eng._conn.execute("PRAGMA table_info(cockpit_messages)").fetchall()
        }
        for col in (
            "source_client_app",
            "source_model_id",
            "source_conversation_id",
            "source_verified",
            "reply_to_message_id",
            "target_model_id",
            "target_conversation_id",
        ):
            self.assertIn(col, msg_cols)

        cur_table = eng._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='cockpit_reader_cursors'"
        ).fetchone()
        self.assertIsNotNone(cur_table)

        msg_row = eng._conn.execute(
            "SELECT message_id, content, progress_summary FROM cockpit_messages WHERE message_id='msg-v2-old-1'"
        ).fetchone()
        self.assertIsNotNone(msg_row)
        self.assertEqual(msg_row["content"], "legacy v2 message preserved")
        self.assertEqual(msg_row["progress_summary"], "")

        sel_row = eng._conn.execute(
            "SELECT conversation_id, show_progress_summary FROM cockpit_selected_sessions WHERE conversation_id='sess-v2-old'"
        ).fetchone()
        self.assertIsNotNone(sel_row)
        self.assertEqual(sel_row["show_progress_summary"], 0)

    def test_codex_readonly_adapter_selected_only_and_zero_encrypted_cot(self) -> None:
        sess = self._login("p2-codex-otp-0001")

        # 1. Overview MUST NOT auto-scan Codex rollout files
        ov0 = self.hub.get("/api/v1/cockpit/overview", headers=sess)
        self.assertEqual(ov0.status_code, 200)
        self.assertNotIn("PRIVATE_UNSELECTED_CODEX_CONTENT", ov0.text)
        self.assertNotIn("ENCRYPTED_INTERNAL_COT_MUST_NEVER_LEAK", ov0.text)

        # 2. Path traversal rejected and unselected Codex session is never mirrored
        creader = CodexTranscriptReader(self.codex_dir)
        self.assertEqual(creader.read_visible_messages("../outside"), [])
        unselected_res = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gpt-6.2-sol&conversation_id=codex-thread-9999",
            headers=sess,
        )
        self.assertEqual(unselected_res.status_code, 200)
        self.assertEqual(unselected_res.json()["messages"], [])
        self.assertNotIn("PRIVATE_UNSELECTED_CODEX_CONTENT", unselected_res.text)

        # 3. Owner selects ONE Codex session -> overview & messages mirror visible events, usage, source & last_updated
        sel = self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "gpt-6.2-sol", "conversation_id": "codex-thread-0001"},
            headers=sess,
        )
        self.assertEqual(sel.status_code, 201, sel.text)

        ov1 = self.hub.get("/api/v1/cockpit/overview", headers=sess).json()
        sol = next(m for m in ov1["models"] if m["model_id"] == "gpt-6.2-sol")
        self.assertEqual(sol["observed_model"], "gpt-6.2-sol")
        self.assertEqual(sol["input_tokens"], 2400)
        self.assertEqual(sol["output_tokens"], 480)
        self.assertEqual(sol["channel_label"], "Codex 选定日志镜像")

        # Default: show_progress_summary OFF -> public summary hidden, encrypted_content NEVER present
        m_off = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gpt-6.2-sol&conversation_id=codex-thread-0001",
            headers=sess,
        )
        self.assertEqual(m_off.status_code, 200)
        body_off = m_off.json()
        self.assertEqual(body_off["event_source"], "Codex 本地会话日志（只读）")
        self.assertTrue(body_off["last_updated"])
        self.assertFalse(body_off["show_progress_summary"])
        self.assertNotIn("ENCRYPTED_INTERNAL_COT_MUST_NEVER_LEAK", m_off.text)
        self.assertNotIn("encrypted_content", m_off.text)
        self.assertNotIn("secret-codex-99999999", m_off.text)
        self.assertIn("[REDACTED]", m_off.text)
        self.assertEqual(len(body_off["messages"]), 2)
        self.assertEqual(body_off["messages"][1]["tool_calls"][0]["name"], "exec_command")
        self.assertEqual(body_off["messages"][1]["progress_summary"], "")
        self.assertEqual(body_off["messages"][1]["summary_source"], "")

        # Opt-in ON -> explicit public summary_text shown with source label; encrypted_content STILL NEVER leaked
        tog = self.hub.post(
            "/api/v1/cockpit/sessions/codex-thread-0001/progress-summary",
            json={"model_id": "gpt-6.2-sol", "enabled": True},
            headers=sess,
        )
        self.assertEqual(tog.status_code, 200)
        m_on = self.hub.get(
            "/api/v1/cockpit/messages?model_id=gpt-6.2-sol&conversation_id=codex-thread-0001",
            headers=sess,
        )
        self.assertEqual(m_on.status_code, 200)
        body_on = m_on.json()
        self.assertTrue(body_on["show_progress_summary"])
        self.assertIn("Checking Codex read-only adapter boundaries.", body_on["messages"][1]["progress_summary"])
        self.assertEqual(body_on["messages"][1]["summary_source"], "Codex 公开摘要")
        self.assertNotIn("ENCRYPTED_INTERNAL_COT_MUST_NEVER_LEAK", m_on.text)
        self.assertNotIn("encrypted_content", m_on.text)

    @unittest.skipUnless(zstd_decompression_available(), "requires Python 3.14+ compression.zstd or zstandard")
    def test_deepseek_zstd_partial_frame_append_and_zero_raw_reasoning(self) -> None:
        sess = self._login("p2-dsh-partial-0001")

        # Seed an unselected DeepSeek session -> MUST NEVER be auto-scanned or mirrored
        unselected_path = self.deepseek_dir / "ws-alpha" / "session-dsh-9999" / "session.v4.jsonl.zstd"
        unselected_path.parent.mkdir(parents=True, exist_ok=True)
        unselected_path.write_bytes(
            _compress_zstd_frame(
                {
                    "type": "user/message",
                    "seq": 1,
                    "time": 1796580000000,
                    "data": {"id": "u-unselected", "content": [{"type": "text", "text": "PRIVATE_UNSELECTED_DSH_CONTENT"}]},
                }
            )
        )

        ov0 = self.hub.get("/api/v1/cockpit/overview", headers=sess)
        self.assertEqual(ov0.status_code, 200)
        self.assertNotIn("PRIVATE_UNSELECTED_DSH_CONTENT", ov0.text)

        dreader = DeepSeekZstdTranscriptReader(self.deepseek_dir)
        self.assertEqual(dreader.read_visible_messages("../outside"), [])
        unsel_msgs = self.hub.get(
            "/api/v1/cockpit/messages?model_id=deepseek-v4.1-flash-1017&conversation_id=session-dsh-9999",
            headers=sess,
        )
        self.assertEqual(unsel_msgs.status_code, 200)
        self.assertEqual(unsel_msgs.json()["messages"], [])
        self.assertNotIn("PRIVATE_UNSELECTED_DSH_CONTENT", unsel_msgs.text)

        # Prepare target selected session with Frame 1 complete + Frame 2 half-written
        target_path = self.deepseek_dir / "ws-alpha" / "session-dsh-0001" / "session.v4.jsonl.zstd"
        target_path.parent.mkdir(parents=True, exist_ok=True)
        frame1 = _compress_zstd_frame(
            {"type": "model/selection", "seq": 1, "time": 1796581000000, "data": {"provider": "deepseek", "model": "deepseek-flash"}},
            {"type": "session/title", "seq": 2, "time": 1796581000100, "data": {"title": "DeepSeek 只读适配验收"}},
            {"type": "turn/start", "seq": 3, "time": 1796581000200, "data": {"turn": 1}},
            {
                "type": "user/message",
                "seq": 4,
                "time": 1796581000300,
                "data": {
                    "id": "u-msg-1",
                    "content": [{"type": "text", "text": "请检查半帧追加，并忽略 Bearer secret-dsh-77777777"}],
                },
            },
        )
        frame2 = _compress_zstd_frame(
            {
                "type": "assistant/message",
                "seq": 5,
                "time": 1796581002000,
                "data": {
                    "turn": 1,
                    "step": 1,
                    "usage": {"inputTokens": 3100, "outputTokens": 220},
                    "stream": [{"type": "reasoning-delta", "text": "DSH_STREAM_THOUGHT_MUST_NEVER_LEAK"}],
                    "message": {
                        "id": "a-msg-1",
                        "role": "assistant",
                        "content": [
                            {"type": "reasoning", "text": "DSH_RAW_REASONING_MUST_NEVER_LEAK"},
                            {"type": "tool-call", "id": "call-dsh-1", "name": "read_file", "arguments": "{}"},
                            {"type": "text", "text": "半帧补齐后已正常解析可见回复。"},
                        ],
                    },
                },
            },
            # Standalone tool/call with SAME callId must be deduplicated against assistant/message tool-call
            {"type": "tool/call", "seq": 6, "time": 1796581002100, "data": {"turn": 1, "step": 1, "callId": "call-dsh-1", "name": "read_file"}},
            {"type": "tool/result", "seq": 7, "time": 1796581002500, "data": {"turn": 1, "step": 1, "message": {"toolCallId": "call-dsh-1", "isError": False}}},
            {"type": "turn/end", "seq": 8, "time": 1796581003000, "data": {"turn": 1}},
        )

        # Write Frame 1 + partial Frame 2 (cut in the middle)
        cut = len(frame2) // 2
        target_path.write_bytes(frame1 + frame2[:cut])

        sel = self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "deepseek-v4.1-flash-1017", "conversation_id": "dsh-0001"},
            headers=sess,
        )
        self.assertEqual(sel.status_code, 201, sel.text)

        cockpit_svc = self.hub_app.state.cockpit
        sig_partial = cockpit_svc.state_signature()

        m_partial = self.hub.get(
            "/api/v1/cockpit/messages?model_id=deepseek-v4.1-flash-1017&conversation_id=dsh-0001",
            headers=sess,
        )
        self.assertEqual(m_partial.status_code, 200)
        body_partial = m_partial.json()
        self.assertEqual(body_partial["event_source"], "DeepSeek 本地会话日志（只读）")
        self.assertTrue(body_partial["last_updated"])
        self.assertEqual(len(body_partial["messages"]), 1)
        self.assertEqual(body_partial["messages"][0]["role"], "user")
        self.assertNotIn("secret-dsh-77777777", m_partial.text)
        self.assertIn("[REDACTED]", m_partial.text)

        summ_partial = cockpit_svc.deepseek_reader.summarize_conversation("dsh-0001")
        self.assertIsNotNone(summ_partial)
        self.assertEqual(summ_partial["byte_offset"], len(frame1))
        self.assertEqual(summ_partial["partial_tail_bytes"], cut)

        # Append remaining bytes of Frame 2 -> complete frame parsed, SSE signature changes, zero raw reasoning!
        with target_path.open("ab") as fh:
            fh.write(frame2[cut:])

        sig_complete = cockpit_svc.state_signature()
        self.assertNotEqual(sig_partial, sig_complete)

        m_full = self.hub.get(
            "/api/v1/cockpit/messages?model_id=deepseek-v4.1-flash-1017&conversation_id=dsh-0001",
            headers=sess,
        )
        self.assertEqual(m_full.status_code, 200)
        body_full = m_full.json()
        self.assertEqual(len(body_full["messages"]), 2)
        asst = body_full["messages"][1]
        self.assertEqual(asst["role"], "assistant")
        self.assertIn("半帧补齐后已正常解析可见回复", asst["content"])
        # Tool call deduplicated (1 entry, not 2) and updated with tool/result status "ok"
        self.assertEqual(len(asst["tool_calls"]), 1)
        self.assertEqual(asst["tool_calls"][0]["name"], "read_file")
        self.assertEqual(asst["tool_calls"][0]["summary"], "ok")
        # STRICT ZERO-RAW-REASONING BOUNDARY (API + persisted SQLite cursor!)
        self.assertNotIn("DSH_RAW_REASONING_MUST_NEVER_LEAK", m_full.text)
        self.assertNotIn("DSH_STREAM_THOUGHT_MUST_NEVER_LEAK", m_full.text)
        cursor_rows = self.hub_app.state.v1_engine._conn.execute("SELECT state_json FROM cockpit_reader_cursors").fetchall()
        self.assertTrue(len(cursor_rows) >= 1)
        all_cursor_json = "\n".join(str(r["state_json"]) for r in cursor_rows)
        self.assertNotIn("DSH_RAW_REASONING_MUST_NEVER_LEAK", all_cursor_json)
        self.assertNotIn("DSH_STREAM_THOUGHT_MUST_NEVER_LEAK", all_cursor_json)

        ov = self.hub.get("/api/v1/cockpit/overview", headers=sess).json()
        ds = next(m for m in ov["models"] if m["model_id"] == "deepseek-v4.1-flash-1017")
        self.assertEqual(ds["observed_model"], "deepseek-flash")
        self.assertEqual(ds["input_tokens"], 3100)
        self.assertEqual(ds["output_tokens"], 220)
        self.assertEqual(ds["channel_label"], "DeepSeek 选定日志镜像")

    @unittest.skipUnless(zstd_decompression_available(), "requires Python 3.14+ compression.zstd or zstandard")
    def test_deepseek_zstd_reconnect_resume_truncation_rotation_and_dedup(self) -> None:
        target_path = self.deepseek_dir / "ws-alpha" / "session-dsh-resume" / "session.v4.jsonl.zstd"
        target_path.parent.mkdir(parents=True, exist_ok=True)
        store = _SQLiteReaderCursorStore(self.hub_app.state.v1_engine)

        f1 = _compress_zstd_frame(
            {"type": "model/selection", "seq": 1, "time": 1796582000000, "data": {"model": "deepseek-flash"}},
            {"type": "user/message", "seq": 2, "time": 1796582000100, "data": {"id": "u-1", "content": [{"type": "text", "text": "第一轮消息"}]}},
        )
        f2 = _compress_zstd_frame(
            {
                "type": "assistant/message",
                "seq": 3,
                "time": 1796582000500,
                "data": {"message": {"id": "a-1", "content": [{"type": "text", "text": "第一轮回复"}]}},
            }
        )
        target_path.write_bytes(f1 + f2)

        # 1. Reader 1 reads f1 + f2 and persists confirmed cursor
        r1 = DeepSeekZstdTranscriptReader(self.deepseek_dir, cursor_store=store)
        s1 = r1.sync_session("dsh-resume")
        self.assertIsNotNone(s1)
        self.assertEqual(s1["byte_offset"], len(f1) + len(f2))
        self.assertEqual(len(r1.read_visible_messages("dsh-resume")), 2)

        # Repeated refresh produces exact same 2 messages (no duplicates)
        self.assertEqual(len(r1.read_visible_messages("dsh-resume")), 2)

        # 2. Simulate disconnect & reconnect with a brand-new reader instance; append f3 + duplicate replay of f2!
        f3 = _compress_zstd_frame(
            {"type": "user/message", "seq": 4, "time": 1796582002000, "data": {"id": "u-2", "content": [{"type": "text", "text": "重连后新消息"}]}}
        )
        with target_path.open("ab") as fh:
            fh.write(f2)  # duplicate replayed frame!
            fh.write(f3)

        r2 = DeepSeekZstdTranscriptReader(self.deepseek_dir, cursor_store=store)
        s2 = r2.sync_session("dsh-resume")
        self.assertIsNotNone(s2)
        self.assertEqual(s2["reset_reason"], "")
        self.assertEqual(s2["resets_count"], 0)
        self.assertEqual(s2["byte_offset"], len(f1) + len(f2) + len(f2) + len(f3))
        self.assertGreaterEqual(s2["duplicates_skipped"], 1)
        msgs_after_reconnect = r2.read_visible_messages("dsh-resume")
        self.assertEqual([m["content"] for m in msgs_after_reconnect], ["第一轮消息", "第一轮回复", "重连后新消息"])

        # 3. Log truncation (file shrinks below confirmed byte_offset) -> detected & cleanly reset
        f_trunc = _compress_zstd_frame(
            {"type": "user/message", "seq": 1, "time": 1796582010000, "data": {"id": "u-trunc", "content": [{"type": "text", "text": "截断后的新会话"}]}}
        )
        self.assertLess(len(f_trunc), s2["byte_offset"])
        target_path.write_bytes(f_trunc)

        s3 = r2.sync_session("dsh-resume")
        self.assertIsNotNone(s3)
        self.assertEqual(s3["reset_reason"], "truncated")
        self.assertEqual(s3["resets_count"], 1)
        self.assertEqual([m["content"] for m in r2.read_visible_messages("dsh-resume")], ["截断后的新会话"])

        # 4. Log rotation/replacement (DIFFERENT header AND larger size than previous byte_offset!) -> detected via prefix hash/inode
        f_rot = _compress_zstd_frame(
            {"type": "model/selection", "seq": 1, "time": 1796582020000, "data": {"model": "deepseek-v4.1-flash"}},
            {"type": "user/message", "seq": 2, "time": 1796582020100, "data": {"id": "u-rot-1", "content": [{"type": "text", "text": "轮换后的新日志文件，体积更大以确保通过前缀哈希识别轮换而非仅靠长度"}]}},
            {
                "type": "assistant/message",
                "seq": 3,
                "time": 1796582020500,
                "data": {"message": {"id": "a-rot-1", "content": [{"type": "text", "text": "轮换识别成功，旧内容已清空，仅展示新日志事件。"}]}},
            },
        )
        self.assertGreater(len(f_rot), s3["byte_offset"])
        tmp_rot = target_path.with_suffix(".zstd.new")
        tmp_rot.write_bytes(f_rot)
        tmp_rot.replace(target_path)

        s4 = r2.sync_session("dsh-resume")
        self.assertIsNotNone(s4)
        self.assertEqual(s4["reset_reason"], "rotated")
        self.assertEqual(s4["resets_count"], 2)
        self.assertEqual(
            [m["content"] for m in r2.read_visible_messages("dsh-resume")],
            [
                "轮换后的新日志文件，体积更大以确保通过前缀哈希识别轮换而非仅靠长度",
                "轮换识别成功，旧内容已清空，仅展示新日志事件。",
            ],
        )

    @unittest.skipUnless(zstd_decompression_available(), "requires Python 3.14+ compression.zstd or zstandard")
    def test_deepseek_zstd_cross_frame_split_utf8_and_reasoning_never_persisted_to_sqlite(self) -> None:
        target_path = self.deepseek_dir / "ws-alpha" / "session-dsh-utf8" / "session.v4.jsonl.zstd"
        target_path.parent.mkdir(parents=True, exist_ok=True)
        store = _SQLiteReaderCursorStore(self.hub_app.state.v1_engine)

        # Frame 0: cleanly terminated complete event -> establishes a safe checkpoint offset
        frame0 = _compress_zstd_frame(
            {"type": "model/selection", "seq": 1, "time": 1796583000000, "data": {"model": "deepseek-flash"}},
            {"type": "user/message", "seq": 2, "time": 1796583000100, "data": {"id": "u-safe-0", "content": [{"type": "text", "text": "安全检查点之前的完整事件"}]}},
        )

        # Build ONE JSONL event containing BOTH raw reasoning AND multi-byte UTF-8 Chinese text
        # Split it into TWO COMPLETE zstd frames right inside a 3-byte Chinese UTF-8 character ("中")!
        split_event = {
            "type": "assistant/message",
            "seq": 3,
            "time": 1796583001000,
            "data": {
                "message": {
                    "id": "a-split-utf8",
                    "role": "assistant",
                    "content": [
                        {"type": "reasoning", "text": "CROSS_FRAME_RAW_REASONING_NEVER_ON_DISK_秘密推理"},
                        {"type": "text", "text": "跨帧中文测试：你好世界，完整无乱码。"},
                    ],
                }
            },
        }
        # Also include a complete event inside Frame 1 BEFORE the half-line to verify restart dedup!
        ev_mid = {
            "type": "user/message",
            "seq": 25,
            "time": 1796583000500,
            "data": {"id": "u-mid-1", "content": [{"type": "text", "text": "同帧前导完整事件"}]},
        }
        ev_mid_bytes = (json.dumps(ev_mid, ensure_ascii=False) + "\n").encode("utf-8")
        split_line_bytes = (json.dumps(split_event, ensure_ascii=False) + "\n").encode("utf-8")

        # Locate UTF-8 bytes of "中" (\xe4\xb8\xad) and cut right after byte 1 (\xe4) so UTF-8 char spans 2 frames!
        zh_marker = "中文测试".encode("utf-8")
        cut_idx = split_line_bytes.index(zh_marker) + 1
        self.assertGreater(cut_idx, split_line_bytes.index(b"CROSS_FRAME_RAW_REASONING_NEVER_ON_DISK"))

        frame1 = _compress_zstd_bytes(ev_mid_bytes + split_line_bytes[:cut_idx])
        frame2 = _compress_zstd_bytes(split_line_bytes[cut_idx:])

        # Step 1: Write Frame 0 + Frame 1 (complete zstd frame, but ends mid-JSONL-line & mid-UTF-8-char!)
        target_path.write_bytes(frame0 + frame1)
        r1 = DeepSeekZstdTranscriptReader(self.deepseek_dir, cursor_store=store)
        s1 = r1.sync_session("dsh-utf8")
        self.assertIsNotNone(s1)
        # In-memory read offset advanced past frame1, but safe persisted checkpoint stayed at len(frame0)!
        self.assertEqual(s1["byte_offset"], len(frame0) + len(frame1))
        self.assertEqual(s1["safe_byte_offset"], len(frame0))
        self.assertEqual([m["content"] for m in r1.read_visible_messages("dsh-utf8")], ["安全检查点之前的完整事件", "同帧前导完整事件"])

        # Inspect SQLite directly: byte_offset MUST be safe checkpoint (len(frame0)), ZERO pending_line & ZERO reasoning!
        row = self.hub_app.state.v1_engine._conn.execute(
            "SELECT byte_offset, state_json FROM cockpit_reader_cursors WHERE session_key='deepseek_harness:dsh-utf8'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["byte_offset"], len(frame0))
        state_raw = str(row["state_json"])
        self.assertNotIn("pending_line", state_raw)
        self.assertNotIn("CROSS_FRAME_RAW_REASONING_NEVER_ON_DISK", state_raw)
        self.assertNotIn("秘密推理", state_raw)

        # Step 2: Simulate process restart after Frame 2 arrives -> resumes from safe checkpoint, deduplicates, zero mojibake!
        with target_path.open("ab") as fh:
            fh.write(frame2)

        r2 = DeepSeekZstdTranscriptReader(self.deepseek_dir, cursor_store=store)
        s2 = r2.sync_session("dsh-utf8")
        self.assertIsNotNone(s2)
        self.assertEqual(s2["resets_count"], 0)
        self.assertEqual(s2["safe_byte_offset"], len(frame0) + len(frame1) + len(frame2))
        self.assertGreaterEqual(s2["duplicates_skipped"], 1)  # u-mid-1 re-read from safe checkpoint & deduplicated!

        msgs = r2.read_visible_messages("dsh-utf8")
        self.assertEqual(
            [m["content"] for m in msgs],
            [
                "安全检查点之前的完整事件",
                "同帧前导完整事件",
                "跨帧中文测试：你好世界，完整无乱码。",
            ],
        )
        dumped_msgs = json.dumps(msgs, ensure_ascii=False)
        self.assertNotIn("\ufffd", dumped_msgs)
        self.assertNotIn("CROSS_FRAME_RAW_REASONING_NEVER_ON_DISK", dumped_msgs)
        self.assertNotIn("秘密推理", dumped_msgs)

        row_after = self.hub_app.state.v1_engine._conn.execute(
            "SELECT byte_offset, state_json FROM cockpit_reader_cursors WHERE session_key='deepseek_harness:dsh-utf8'"
        ).fetchone()
        self.assertEqual(row_after["byte_offset"], len(frame0) + len(frame1) + len(frame2))
        self.assertNotIn("CROSS_FRAME_RAW_REASONING_NEVER_ON_DISK", str(row_after["state_json"]))
        self.assertNotIn("秘密推理", str(row_after["state_json"]))

    def test_deepseek_zstd_missing_decompression_reports_explicit_ui_status(self) -> None:
        sess = self._login("p2-dsh-nozstd-0001")

        target_path = self.deepseek_dir / "ws-alpha" / "session-dsh-nozstd" / "session.v4.jsonl.zstd"
        target_path.parent.mkdir(parents=True, exist_ok=True)
        # Write raw zstd magic bytes directly so this test runs even without any zstd library installed
        target_path.write_bytes(b"\x28\xb5\x2f\xfd\x00\x00\x00\x00")

        # Simulate Python 3.11-3.13 without stdlib compression.zstd or optional zstandard
        orig_reader = self.hub_app.state.cockpit.deepseek_reader
        self.hub_app.state.cockpit.deepseek_reader = DeepSeekZstdTranscriptReader(
            self.deepseek_dir, zstd_available=False
        )
        self.addCleanup(setattr, self.hub_app.state.cockpit, "deepseek_reader", orig_reader)

        sel = self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "deepseek-v4.1-flash-1017", "conversation_id": "dsh-nozstd"},
            headers=sess,
        )
        self.assertEqual(sel.status_code, 201, sel.text)

        ov = self.hub.get("/api/v1/cockpit/overview", headers=sess).json()
        ds = next(m for m in ov["models"] if m["model_id"] == "deepseek-v4.1-flash-1017")
        self.assertIn("缺少解压支持", ds["channel_label"])
        self.assertIn("缺少解压支持", ds["activity"])

        m_res = self.hub.get(
            "/api/v1/cockpit/messages?model_id=deepseek-v4.1-flash-1017&conversation_id=dsh-nozstd",
            headers=sess,
        )
        self.assertEqual(m_res.status_code, 200)
        body = m_res.json()
        self.assertTrue(body["decompression_missing"])
        self.assertIn("缺少解压支持", body["decompression_notice"])
        self.assertIn("zstandard", body["decompression_notice"])
        self.assertIn("缺少解压支持", body["event_source"])

        js_text = self.hub.get("/workbench.js").text
        self.assertIn("decompression_missing", js_text)
        self.assertIn("缺少解压支持", js_text)

    def test_p0_reply_to_source_neon_to_gpt_and_back_zero_manual_id_copy(self) -> None:
        sess = self._login("p2-reply-src-0001")
        neon_conv = "aaaa1111-bbbb-cccc-dddd-eeeeeeee0001"

        # 1. Issue scoped MCP bindings for GPT and DeepSeek
        b_gpt = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            json={"client_app": "chatgpt", "model_id": "gpt-6.2-sol", "session_id": "sess-chatgpt-p0"},
            headers=self._owner_headers(),
        )
        self.assertEqual(b_gpt.status_code, 201, b_gpt.text)
        tok_gpt = b_gpt.json()["mcp_token"]

        b_ds = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            json={"client_app": "deepseek_harness", "model_id": "deepseek-v4.1-flash-1017", "session_id": "sess-ds-p0"},
            headers=self._owner_headers(),
        )
        self.assertEqual(b_ds.status_code, 201, b_ds.text)
        tok_ds = b_ds.json()["mcp_token"]

        # 2. Spoofed / non-existent source session MUST be rejected (422 SOURCE_SESSION_UNVERIFIED)
        spoof = self.hub.post(
            "/api/v1/cockpit/send",
            json={
                "model_id": "gpt-6.2-sol",
                "session_id": "sess-chatgpt-p0",
                "content": "伪造来源复核请求",
                "source_model_id": "gemini-neon",
                "source_conversation_id": "ffff0000-0000-0000-0000-000000000000",
            },
            headers=sess,
        )
        self.assertEqual(spoof.status_code, 422)
        self.assertEqual(spoof.json()["code"], "SOURCE_SESSION_UNVERIFIED")

        # 3. Neon sends review request to GPT inbox (Neon session exists locally, not yet selected/bound)
        sent = self.hub.post(
            "/api/v1/cockpit/send",
            json={
                "model_id": "gpt-6.2-sol",
                "session_id": "sess-chatgpt-p0",
                "content": "请复核 PR #26 的晚写盘回归测试",
                "source_model_id": "gemini-neon",
                "source_conversation_id": neon_conv,
            },
            headers=sess,
        )
        self.assertEqual(sent.status_code, 201, sent.text)
        sent_body = sent.json()
        req_mid = sent_body["message_id"]
        self.assertEqual(sent_body["delivery_status"], "QUEUED")
        self.assertIn("已写入本地", sent_body["delivery_label"])
        self.assertTrue(sent_body["source_verified"])
        self.assertEqual(sent_body["reply_target"]["model_id"], "gemini-neon")
        self.assertEqual(sent_body["reply_target"]["conversation_id"], neon_conv)
        self.assertFalse(sent_body["reply_target"]["bound"])
        self.assertTrue(sent_body["reply_target"]["can_bind_local"])

        # 4. GPT polls inbox via MCP -> sees LEASED + verified reply_target, then acks -> DELIVERED
        polled = self.hub.post(
            "/api/v1/cockpit/mcp/poll",
            json={"lease_seconds": 60},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(polled.status_code, 200)
        msg_item = polled.json()["messages"][0]
        self.assertEqual(msg_item["message_id"], req_mid)
        self.assertEqual(msg_item["delivery_status"], "LEASED")
        self.assertIn("已发往目标会话", msg_item["delivery_label"])
        self.assertTrue(msg_item["reply_target"]["verified"])
        self.assertEqual(msg_item["reply_target"]["conversation_id"], neon_conv)
        self.assertFalse(msg_item["reply_target"]["bound"])

        acked = self.hub.post(
            "/api/v1/cockpit/mcp/ack",
            json={"message_id": req_mid, "lease_id": msg_item["lease_id"]},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(acked.status_code, 200)
        self.assertEqual(acked.json()["delivery_status"], "DELIVERED")
        self.assertEqual(acked.json()["delivery_label"], "对方已确认")

        # 5. Cross-scope MCP credential (DeepSeek) CANNOT reply to GPT's inbox message
        cross = self.hub.post(
            "/api/v1/cockpit/mcp/reply-to-source",
            json={"reply_to_message_id": req_mid, "content": "越权回复"},
            headers=self._mcp_headers(tok_ds),
        )
        self.assertEqual(cross.status_code, 403)
        self.assertEqual(cross.json()["code"], "CREDENTIAL_SCOPE_MISMATCH")

        # 6. Replying BEFORE target Neon session is bound -> 409 TARGET_SESSION_NOT_BOUND with suggested_bind
        unbound_reply = self.hub.post(
            "/api/v1/cockpit/mcp/reply-to-source",
            json={"reply_to_message_id": req_mid, "content": "复核通过，可以推进"},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(unbound_reply.status_code, 409, unbound_reply.text)
        unbound_body = unbound_reply.json()
        self.assertEqual(unbound_body["code"], "TARGET_SESSION_NOT_BOUND")
        self.assertEqual(unbound_body["suggested_bind"]["model_id"], "gemini-neon")
        self.assertEqual(unbound_body["suggested_bind"]["conversation_id"], neon_conv)
        self.assertTrue(unbound_body["suggested_bind"]["can_bind_local"])
        self.assertEqual(len(self.agy_driver.sent), 0)

        # 7. Owner binds via suggested_bind (zero manual ID hunting) -> GPT replies directly back to exact Neon session!
        bind_res = self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={
                "model_id": unbound_body["suggested_bind"]["model_id"],
                "conversation_id": unbound_body["suggested_bind"]["conversation_id"],
            },
            headers=sess,
        )
        self.assertEqual(bind_res.status_code, 201, bind_res.text)

        ok_reply = self.hub.post(
            "/api/v1/cockpit/mcp/reply-to-source",
            json={"reply_to_message_id": req_mid, "content": "复核通过，已确认 3 条回归测试覆盖到位。"},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(ok_reply.status_code, 201, ok_reply.text)
        reply_body = ok_reply.json()
        self.assertEqual(reply_body["recipient"]["model_id"], "gemini-neon")
        self.assertEqual(reply_body["recipient"]["conversation_id"], neon_conv)
        # Honest delivery status: Antigravity agentapi has NO recipient ack -> SENT (never DELIVERED!)
        self.assertEqual(reply_body["delivery_status"], "SENT")
        self.assertIn("已发往目标会话", reply_body["delivery_label"])
        self.assertNotIn("对方已确认", reply_body["delivery_label"])
        self.assertEqual(len(self.agy_driver.sent), 1)
        self.assertEqual(self.agy_driver.sent[0]["conversation_id"], neon_conv)
        self.assertIn("复核通过", self.agy_driver.sent[0]["content"])

        # Target message in Neon's thread carries verified reply_target pointing back to GPT for round-trip!
        neon_reply_mid = reply_body["target_message"]["message_id"]
        self.assertTrue(reply_body["target_message"]["reply_target"]["verified"])
        self.assertEqual(reply_body["target_message"]["reply_target"]["model_id"], "gpt-6.2-sol")
        self.assertEqual(reply_body["target_message"]["reply_target"]["conversation_id"], "sess-chatgpt-p0")
        self.assertTrue(reply_body["target_message"]["reply_target"]["bound"])

        # 8. Owner UI can reply back from Neon's thread directly to GPT's inbox (QUEUED until GPT polls & acks)
        ui_roundtrip = self.hub.post(
            "/api/v1/cockpit/reply-to-source",
            json={"reply_to_message_id": neon_reply_mid, "content": "收到，准备进入下一步。"},
            headers=sess,
        )
        self.assertEqual(ui_roundtrip.status_code, 201, ui_roundtrip.text)
        rt_body = ui_roundtrip.json()
        self.assertEqual(rt_body["recipient"]["model_id"], "gpt-6.2-sol")
        self.assertEqual(rt_body["recipient"]["conversation_id"], "sess-chatgpt-p0")
        self.assertEqual(rt_body["delivery_status"], "QUEUED")
        self.assertIn("已写入本地", rt_body["delivery_label"])
        receiver_id = rt_body["target_message"]["message_id"]
        sender_id = rt_body["outbound_record"]["message_id"]

        def sender_copy():
            messages = self.hub.get(
                "/api/v1/cockpit/messages",
                params={"model_id": "gemini-neon", "conversation_id": neon_conv},
                headers=sess,
            ).json()["messages"]
            return next(record for record in messages if record["message_id"] == sender_id)

        self.assertEqual(sender_copy()["delivery_status"], "QUEUED")
        self.assertEqual(
            self.hub.get("/api/v1/cockpit/overview", headers=self._mcp_headers(tok_gpt)).status_code,
            403,
        )
        leased = self.hub.post(
            "/api/v1/cockpit/mcp/poll", json={"message_ids": [receiver_id]},
            headers=self._mcp_headers(tok_gpt),
        ).json()["messages"]
        self.assertEqual(len(leased), 1)
        self.assertEqual(sender_copy()["delivery_status"], "LEASED")
        acked = self.hub.post(
            "/api/v1/cockpit/mcp/ack",
            json={"message_id": receiver_id, "lease_id": leased[0]["lease_id"]},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(acked.status_code, 200, acked.text)
        self.assertEqual(sender_copy()["delivery_status"], "DELIVERED")
        self.assertEqual(sender_copy()["acked_at"], acked.json()["acked_at"])

        # 9. Hard PAUSED enforcement still blocks reply-to-source targeting PAUSED Claude
        claude_conv = "aaaa1111-bbbb-cccc-dddd-eeeeeeee0002"
        self.hub.post(
            "/api/v1/cockpit/sessions/select",
            json={"model_id": "claude-sonnet-5.5", "conversation_id": claude_conv},
            headers=sess,
        )
        from_claude = self.hub.post(
            "/api/v1/cockpit/send",
            json={
                "model_id": "gpt-6.2-sol",
                "session_id": "sess-chatgpt-p0",
                "content": "来自历史 Claude 会话的引用",
                "source_model_id": "claude-sonnet-5.5",
                "source_conversation_id": claude_conv,
            },
            headers=sess,
        )
        self.assertEqual(from_claude.status_code, 201, from_claude.text)
        paused_reply = self.hub.post(
            "/api/v1/cockpit/mcp/reply-to-source",
            json={"reply_to_message_id": from_claude.json()["message_id"], "content": "尝试回复暂停的 Claude"},
            headers=self._mcp_headers(tok_gpt),
        )
        self.assertEqual(paused_reply.status_code, 403)
        self.assertEqual(paused_reply.json()["code"], "MODEL_PAUSED")
        self.assertEqual(len(self.agy_driver.sent), 1)

    def test_p0_honest_delivery_status_and_p1_unlock_screen_states(self) -> None:
        # 1. P1: Direct access to /api/hub/session without cookie -> NO_BROWSER_SESSION
        no_sess = self.hub.get("/api/hub/session")
        self.assertEqual(no_sess.status_code, 401)
        self.assertEqual(no_sess.json()["code"], "NO_BROWSER_SESSION")
        self.assertFalse(no_sess.json()["authenticated"])

        # 2. P1: Expired or already-used bootstrap link -> BOOTSTRAP_EXPIRED_OR_USED
        expired_code = "p1-expired-otp-0001"
        digest = hashlib.sha256(expired_code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() - 10}),
            encoding="utf-8",
        )
        exp_res = self.hub.post("/api/hub/session/exchange", json={"code": expired_code}, headers={"Origin": ORIGIN})
        self.assertEqual(exp_res.status_code, 401)
        self.assertEqual(exp_res.json()["code"], "BOOTSTRAP_EXPIRED_OR_USED")

        missing_res = self.hub.post(
            "/api/hub/session/exchange",
            json={"code": "p1-missing-otp-9999"},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(missing_res.status_code, 401)
        self.assertEqual(missing_res.json()["code"], "BOOTSTRAP_EXPIRED_OR_USED")

        # 3. Stale browser session cookie -> SESSION_EXPIRED
        stale_res = self.hub.get("/api/hub/session", headers={"Cookie": "meow_hub_session=stale-cookie-value"})
        self.assertEqual(stale_res.status_code, 401)
        self.assertEqual(stale_res.json()["code"], "SESSION_EXPIRED")

        # 4. P0: mcp_push_message to own local session uses MIRRORED (never over-claims DELIVERED)
        sess = self._login("p2-honest-otp-0001")
        b_gpt = self.hub.post(
            "/api/v1/cockpit/mcp/bindings",
            json={"client_app": "chatgpt", "model_id": "gpt-6.2-sol", "session_id": "sess-honest-01"},
            headers=self._owner_headers(),
        ).json()
        pushed = self.hub.post(
            "/api/v1/cockpit/mcp/message",
            json={"role": "assistant", "content": "本地会话记录，不是发往对方的回执"},
            headers=self._mcp_headers(b_gpt["mcp_token"]),
        )
        self.assertEqual(pushed.status_code, 201)
        self.assertEqual(pushed.json()["delivery_status"], "MIRRORED")
        self.assertNotEqual(pushed.json()["delivery_status"], "DELIVERED")

        # 5. HTML & JS hygiene: zero inline styles, recipient bar, honest delivery labels, and P1 lock guide
        html = self.hub.get("/").text
        self.assertNotIn('style="', html)
        self.assertIn("unlock-badge", html)
        self.assertIn("unlock-guide", html)
        self.assertIn("fresh_preview_url.local.txt", html)

        js_text = self.hub.get("/workbench.js").text
        self.assertIn("cockpit-recipient-bar", js_text)
        self.assertIn("已写入本地（待对方领取）", js_text)
        self.assertIn("已发往目标会话（无对方回执）", js_text)
        self.assertIn("对方已确认", js_text)
        self.assertIn("/api/v1/cockpit/reply-to-source", js_text)
        self.assertIn("BOOTSTRAP_EXPIRED_OR_USED", js_text)
        self.assertIn("NO_BROWSER_SESSION", js_text)


if __name__ == "__main__":
    unittest.main()
