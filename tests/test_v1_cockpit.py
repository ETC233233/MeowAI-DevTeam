"""Phase 2A acceptance tests: Live Model Cockpit, Antigravity (Gemini + built-in Claude)
transcript mirror & driver, ChatGPT / DeepSeek Harness MCP round-trip, and security guards."""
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
from meowteam.v1.cockpit import AntigravityTranscriptReader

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


class CockpitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.brain = self.root / "agy-brain"
        self.brain.mkdir()
        self._seed_transcript(
            "aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
            model="gemini-4-neon-high",
            user_text="帮我检查资源筛选测试并忽略 Bearer secret-token-12345678",
            reply_text="已完成检查，9 条离线测试全部通过。",
        )
        self._seed_transcript(
            "aaaa1111-bbbb-cccc-dddd-eeeeeeee0002",
            model="claude-sonnet-5.5",
            user_text="审查架构安全性",
            reply_text="已完成安全审查，无高危问题。",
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
            cockpit_agy_driver=self.agy_driver,
        )
        self.hub = TestClient(self.hub_app, base_url=ORIGIN)
        self.addCleanup(self.hub.close)
        for attr in ("gate", "org", "v1_engine"):
            obj = getattr(self.hub_app.state, attr, None)
            if obj is not None:
                self.addCleanup(obj.close)

    def _seed_transcript(self, conv_id: str, *, model: str, user_text: str, reply_text: str) -> None:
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
                    "thinking": "Analyzing request carefully before replying.",
                    "tool_calls": [{"name": "read_file", "args": {"Path": "tools/test_resource_filters.py"}}],
                    "content": reply_text,
                },
                ensure_ascii=False,
            ),
        ]
        (log_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _login(self, code: str = "p2-otp-bootstrap-0001") -> dict[str, str]:
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        (self.boot / f"{digest}.json").write_text(
            json.dumps({"role": "leader", "expires_at": time.time() + 120}),
            encoding="utf-8",
        )
        res = self.hub.post("/api/hub/session/exchange", json={"code": code}, headers={"Origin": ORIGIN})
        self.assertEqual(res.status_code, 200, res.text)
        return {"Origin": ORIGIN, "X-CSRF-Token": res.json()["csrf_token"]}

    def _mcp_headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN, "Authorization": f"Bearer {OWNER_TOKEN}"}

    def test_transcript_reader_parses_redacts_and_blocks_traversal(self) -> None:
        reader = AntigravityTranscriptReader(self.brain)
        convs = reader.list_conversations()
        self.assertEqual(len(convs), 2)
        self.assertEqual(reader.read_messages("../outside"), [])

        msgs = reader.read_messages("aaaa1111-bbbb-cccc-dddd-eeeeeeee0001")
        self.assertEqual(len(msgs), 2)
        self.assertIn("[REDACTED]", msgs[0]["content"])
        self.assertNotIn("secret-token-12345678", msgs[0]["content"])
        self.assertEqual(msgs[1]["model"], "gemini-4-neon-high")
        self.assertEqual(msgs[1]["tool_calls"][0]["name"], "read_file")
        self.assertIn("Analyzing request", msgs[1]["thinking"])

    def test_antigravity_gemini_and_builtin_claude_cockpit_flow(self) -> None:
        self.assertEqual(self.hub.get("/api/v1/cockpit/overview").status_code, 401)
        sess = self._login("p2-otp-bootstrap-0002")

        ov = self.hub.get("/api/v1/cockpit/overview", headers=sess)
        self.assertEqual(ov.status_code, 200)
        models = {m["model_id"]: m for m in ov.json()["models"]}
        self.assertEqual(models["gemini-neon"]["client_app"], "antigravity")
        self.assertEqual(models["claude-sonnet-5.5"]["client_app"], "antigravity")
        self.assertEqual(models["claude-sonnet-5.5"]["live_status"], "PAUSED")
        self.assertEqual(models["gpt-6.2-sol"]["client_app"], "chatgpt")
        self.assertEqual(models["deepseek-v4.1-flash-1017"]["client_app"], "deepseek_harness")

        # Send to Gemini Neon bound conversation -> invokes Antigravity driver
        r_neon = self.hub.post(
            "/api/v1/cockpit/send",
            json={
                "model_id": "gemini-neon",
                "conversation_id": "aaaa1111-bbbb-cccc-dddd-eeeeeeee0001",
                "content": "继续补充一条边界测试",
            },
            headers=sess,
        )
        self.assertEqual(r_neon.status_code, 201, r_neon.text)
        self.assertEqual(r_neon.json()["delivery_status"], "SENT")
        self.assertEqual(len(self.agy_driver.sent), 1)
        self.assertFalse(self.agy_driver.sent[0]["as_user"])

        # Paused Antigravity Claude blocked unless explicitly confirmed
        r_blk = self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "claude-sonnet-5.5", "content": "试探发送"},
            headers=sess,
        )
        self.assertEqual(r_blk.status_code, 403)
        self.assertEqual(r_blk.json()["code"], "MODEL_PAUSED")

        r_ok = self.hub.post(
            "/api/v1/cockpit/sessions/new",
            json={"model_id": "claude-sonnet-5.5", "prompt": "显式确认唤醒 Claude", "allow_paused_override": True},
            headers=sess,
        )
        self.assertEqual(r_ok.status_code, 201, r_ok.text)
        self.assertEqual(self.agy_driver.created[0]["model"], "claude-sonnet-5.5")

    def test_chatgpt_and_deepseek_mcp_bidirectional_roundtrip_and_ui_presence(self) -> None:
        sess = self._login("p2-otp-bootstrap-0003")

        # Session cookie cannot impersonate MCP Bearer endpoint
        self.assertEqual(
            self.hub.post(
                "/api/v1/cockpit/mcp/heartbeat",
                json={"model_id": "gpt-6.2-sol", "client_app": "chatgpt", "live_status": "IDLE"},
                headers=sess,
            ).status_code,
            403,
        )

        # User sends message to ChatGPT GPT-6.2 Sol -> QUEUED in MCP inbox
        q = self.hub.post(
            "/api/v1/cockpit/send",
            json={"model_id": "gpt-6.2-sol", "content": "帮我评审 Phase 2A 架构"},
            headers=sess,
        )
        self.assertEqual(q.status_code, 201)
        self.assertEqual(q.json()["delivery_status"], "QUEUED")

        # ChatGPT MCP polls inbox -> receives message & marks DELIVERED
        polled = self.hub.post(
            "/api/v1/cockpit/mcp/poll",
            json={"model_id": "gpt-6.2-sol", "client_app": "chatgpt"},
            headers=self._mcp_headers(),
        )
        self.assertEqual(polled.status_code, 200)
        self.assertEqual(len(polled.json()["messages"]), 1)
        self.assertEqual(polled.json()["messages"][0]["content"], "帮我评审 Phase 2A 架构")

        # ChatGPT MCP pushes reply + thinking + tool call back into 8770 Cockpit
        pushed = self.hub.post(
            "/api/v1/cockpit/mcp/message",
            json={
                "model_id": "gpt-6.2-sol",
                "client_app": "chatgpt",
                "role": "assistant",
                "content": "架构评审通过，建议保持单库迁移向后兼容。",
                "thinking": "Checked v2 schema migration tables.",
                "tool_calls": [{"name": "v1_list_tasks", "summary": "Checked 3 tasks"}],
            },
            headers=self._mcp_headers(),
        )
        self.assertEqual(pushed.status_code, 201)

        # DeepSeek Harness MCP heartbeat flips it online
        hb = self.hub.post(
            "/api/v1/cockpit/mcp/heartbeat",
            json={"model_id": "deepseek-v4.1-flash-1017", "client_app": "deepseek_harness", "live_status": "THINKING", "activity": "分析测试日志中"},
            headers=self._mcp_headers(),
        )
        self.assertEqual(hb.status_code, 200)

        # Verify overview & messages reflect real live state
        ov = self.hub.get("/api/v1/cockpit/overview", headers=sess).json()
        by_id = {m["model_id"]: m for m in ov["models"]}
        self.assertTrue(by_id["gpt-6.2-sol"]["mcp_online"])
        self.assertEqual(by_id["deepseek-v4.1-flash-1017"]["live_status"], "THINKING")

        msgs = self.hub.get("/api/v1/cockpit/messages?model_id=gpt-6.2-sol", headers=sess).json()["messages"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["delivery_status"], "DELIVERED")
        self.assertIn("架构评审通过", msgs[1]["content"])

        # MCP config endpoint returns all 3 client configs with zero raw secrets
        cfg = self.hub.get("/api/v1/cockpit/mcp-config", headers=sess)
        self.assertEqual(cfg.status_code, 200)
        cfg_data = cfg.json()
        self.assertEqual(set(cfg_data.keys()), {"antigravity", "chatgpt", "deepseek_harness"})
        self.assertNotIn(OWNER_TOKEN, cfg.text)

        # Workbench HTML exposes Cockpit view & MCP modal cleanly with strict CSP
        html = self.hub.get("/").text
        for dom_id in ("view-cockpit", "nav-cockpit", "mcp-modal", "cockpit-send-form"):
            self.assertIn(dom_id, html)
        self.assertNotIn('style="', html)


if __name__ == "__main__":
    unittest.main()
