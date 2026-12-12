"""Offline browser regression for the actual static bundle. No server/DB needed.

python tests/workbench_browser.py [--channel msedge] [--shots <directory>]
Requires Python Playwright and an already installed browser; not a live-client test.
"""

import argparse
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "meowteam" / "static"
ORIGIN = "http://workbench.invalid"
TASKS = [
    dict(task_id=f"fixture-{i}", objective=title, status=status, repo_ref=repo, active_attempt_id=attempt,
         updated_at="fixture-rev-1", base_sha="ba" * 20,
         verified_commit_sha="ab" * 20 if status == "VERIFIED" else None, verify_cmd_id="offline")
    for i, (title, status, repo, attempt) in enumerate([
        ("验证实例隔离与目录改名", "OPEN", "meowlauncher", "test-a"),
        ("核对离线回归证据", "VERIFIED", "meowai-devteam", None),
        ("修正空项目的提示", "MERGED", "meowai-devteam", None),
        ("检查窗口主题切换", "OPEN", "meowlauncher", None),
    ])
]
POOLS = [
    dict(pool_id=k, effective_availability=v, in_use_slots=0, max_slots=2)
    for k, v in [("gemini", "STALE"), ("deepseek", "AVAILABLE"), ("claude", "UNKNOWN")]
]
MODELS = [
    dict(model_id=mid, display_name=title, live_status=status, channel_label=client, client_app=client,
         active_conversation_id="fixture-chat" if status == "ACTIVE" else None)
    for mid, title, status, client in [
        ("gemini-neon", "Gemini Neon", "ACTIVE", "antigravity"),
        ("gemini-hydrogen", "Gemini Hydrogen", "PAUSED", "antigravity"),
        ("deepseek", "DeepSeek", "STANDBY", "deepseek_harness"),
    ]
]
EVENTS = [
    dict(event_type=kind, task_id=TASKS[i]["task_id"], source=source, seq=i,
         created_at=f"2026-12-12T09:3{i}:12Z")
    for i, (kind, source) in enumerate([("task.created", "owner"), ("task.verified", "verifier"),
                                        ("task.merged", "owner"), ("task.created", "owner")])
]
OVERVIEW = "/api/v1/engine/overview"
MEMBERS = [
    dict(member_id=mid, name=label, model=mid, role=role, provider="Google", client_kind="antigravity",
         pool_id="gemini", mcp_binding_active=bound, mcp_binding_id="fixture-" + mid, session_id="fixture-" + mid,
         status="ONLINE", status_source="mcp_heartbeat", status_at=1797000000)
    for mid, label, role, bound in [("gemini-neon", "Gemini Neon", "执行", True),
                                   ("gemini-hydrogen", "Gemini Hydrogen", "复核", False)]
]
PREVIEW = "/api/v1/engine/team/preview"
SETTINGS = "/api/v1/engine/settings/deepseek-quota"
PAGES = ("overview", "projects", "v1", "team", "quota", "approvals", "ops", "settings")


class Fixture:
    def __init__(self, browser, shots):
        self.shots = shots
        self.errors, self.writes = [], []
        self.context = browser.new_context(service_workers="block", locale="zh-CN", reduced_motion="reduce")
        self.context.route("**/*", self.route)
        self.page = self.context.new_page()
        self.page.set_default_timeout(4000)
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.failure = ""
        self.expired = False
        self.preview_posts = []
        self.blocked = False
        self.reject = False
        self.data = {
            "/api/hub/session": dict(authenticated=True, role="leader", csrf_token="fixture"),
            "/api/hub/tasks": dict(tasks=[]),
            "/api/hub/org": dict(groups=[dict(members=[], children=[dict(members=MEMBERS, children=[])])]),
            "/api/hub/quotas": dict(
                groups=[dict(id="gemini", provider="Antigravity", plan="Gemini", status="unknown", metrics=[])],
                widget_readings={"gemini": dict(source="合成记录", at="2026-12-12T08:00:00Z", metrics=[
                    dict(label="5 小时", unit="%", value=100, minutes=300),
                    dict(label="每周", unit="%", value=70, minutes=10080),
                ])},
            ),
            OVERVIEW: dict(tasks=TASKS, pools=POOLS, events=EVENTS, overrides=[],
                           profiles=dict(active_route_models=["gemini-neon"], qa_route_models=["gemini-hydrogen"])),
            SETTINGS: dict(configured=False, wake_blockers=["ACCOUNT_UNVERIFIED"], owner_confirmed=True,
                           wallet_budget=dict(task_cap=None, daily_cap=10),
                           wallet_query=dict(code="CURRENT", expires_at=time.time() + 300, balance_cny=12.5)),
            "/api/v1/cockpit/overview": dict(models=MODELS, selected_sessions=[]),
            "/api/v1/cockpit/messages": dict(
                conversation_id="fixture-chat",
                messages=[dict(
                    content="请核对这轮回归记录。", message_id="fixture-message", sender="Gemini Neon",
                    reply_target=dict(display_name="Gemini Neon", conversation_id="fixture-chat",
                                      verified=True, bound=True)
                )],
            ),
        }

    def route(self, route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(ORIGIN + "/"):
            self.errors.append("unexpected origin")
            return route.abort()
        if req.method == "POST" and path == PREVIEW:
            assert req.headers.get("x-csrf-token") == "fixture"
            payload = req.post_data_json
            self.preview_posts.append(payload)
            task = next(t for t in TASKS if t["task_id"] == payload["task_id"])
            weights = dict(leader=50, execute=60, qa=45)
            candidates = [dict(id=m["model"], name=m["name"], blockers=[], samples=0,
                               weights=payload["weights"].get(m["model"], weights)) for m in MEMBERS]
            queues = {role: [dict(id=c["id"], skip=[]) for c in candidates] for role in weights}
            return route.fulfill(json=dict(
                **{k: payload[k] for k in ("task_id", "kind", "mode")},
                stage="qa" if task["status"] == "VERIFIED" else "execute",
                revision=task["updated_at"], sha=task["verified_commit_sha"], candidates=candidates,
                model="gemini-neon", reviewer="gemini-hydrogen", reason="离线用例", roster=dict(queues=queues),
                blockers=["额度未就绪"] if self.blocked else [], runtime=[], saved=None,
            ))
        if req.method != "GET":
            self.writes.append((req.method, path))
            if self.reject and path == "/api/v1/engine/dispatch" and req.method == "POST":
                assert req.headers.get("x-csrf-token") == "fixture" and req.headers["idempotency-key"]
                body = req.post_data_json
                assert body["model"] == body["selection"]["selected_model"] == "gemini-neon"
                assert body["conversation_id"] == "fixture-only" and body["selection"]["revision"] == "fixture-rev-1"
                return route.fulfill(status=409, json={"detail": "离线模拟：门禁拒绝"})
            if path == "/api/v1/engine/tasks" and req.method == "POST":
                assert req.headers.get("x-csrf-token") == "fixture"
                return route.fulfill(json=TASKS[0])
            return route.fulfill(status=403, json={})
        if path in ("/", "/workbench.css", "/workbench.js"):
            return route.fulfill(path=STATIC / (path[1:] or "workbench.html"),
                                 headers={"Content-Security-Policy": "default-src 'self'; object-src 'none'"})
        if path == "/api/v1/cockpit/stream":
            return route.fulfill(status=204)
        if self.expired:
            return route.fulfill(status=401, json={"code": "SESSION_EXPIRED"})
        if path == self.failure:
            return route.fulfill(status=503, json={"detail": "离线测试：数据不可用"})
        if path not in self.data:
            self.errors.append("unexpected request " + path)
            return route.fulfill(status=404, json={})
        return route.fulfill(json=self.data[path])

    def visit(self, view):
        p = self.page
        if p.is_visible("#sidebar-mobile-toggle"):
            p.click("#sidebar-mobile-toggle")
        p.click("#nav-" + view)
        expect(p.locator("#nav-" + view)).to_have_attribute("aria-selected", "true")
        panel = "#v1-tasks-panel" if view == "v1" else "#view-" + view
        expect(p.locator(panel)).to_be_visible()

    def capture(self, name):
        if self.shots:
            self.shots.mkdir(exist_ok=True, parents=True)
            self.page.screenshot(path=self.shots / (name + ".png"), animations="disabled")

    def run(self):
        p = self.page
        p.set_viewport_size(dict(width=1440, height=975))
        p.goto(ORIGIN)
        expect(p.locator("#view-overview")).to_be_visible()
        expect(p.locator("#ov-kpi-running")).to_have_text("1")
        expect(p.locator("#ov-kpi-online")).to_have_text("1 / 2")
        expect(p.locator("#ov-members-grid")).to_contain_text("未核验")
        expect(p.locator("#ov-members-grid .member-row")).to_have_count(2)
        self.capture("desktop-porcelain")
        p.click("#theme-quick-btn")
        expect(p.locator("html")).to_have_attribute("data-theme", "obsidian")
        self.capture("desktop-obsidian")
        p.click("#theme-quick-btn")
        for theme in ("porcelain", "obsidian"):
            for width in (1440, 960, 768, 390, 320):
                p.set_viewport_size(dict(width=width, height=900))
                for view in PAGES:
                    self.visit(view)
                    if width in (1440, 390) and (theme == "porcelain" or view == "overview"):
                        self.capture(f"{view}-{width}-{theme}")
                    self.check_width(width, view)
                print("PASS", theme, width, "x8 sections", flush=True)
            p.click("#theme-quick-btn")
        assert not self.errors and not self.writes, (self.errors, self.writes)
        p.set_viewport_size(dict(width=390, height=880))
        p.click("#sidebar-mobile-toggle")
        expect(p.locator("#sidebar-mobile-toggle")).to_have_attribute("aria-expanded", "true")
        p.keyboard.press("Escape")
        expect(p.locator("#sidebar-mobile-toggle")).to_be_focused()
        p.set_viewport_size(dict(width=1440, height=975))
        p.keyboard.press("Control+k")
        p.fill("#cmd-input", "任务中心")
        p.keyboard.press("Enter")
        expect(p.locator("#v1-tasks-panel")).to_be_visible()
        self.visit("overview")
        p.keyboard.press("ArrowDown")
        expect(p.locator("#nav-projects")).to_be_focused()
        p.keyboard.press("Enter")
        p.click("#proj-cards-grid button")
        p.click("#proj-detail-tasks button")
        task = p.locator("#v1-task-list button").last
        task.focus()
        p.evaluate("loadV1Overview()")
        expect(task).to_be_focused()
        print("PASS sidebar escape, command menu, arrow navigation, project/task and focus after polling")
        p.fill("#v1-objective", "离线回归用例")
        p.click("#v1-create-btn")
        expect(p.locator("#confirm-action-cancel")).to_be_focused()
        p.keyboard.press("Escape")
        expect(p.locator("#v1-create-btn")).to_be_focused()
        expect(p.locator("#v1-objective")).to_have_value("离线回归用例")
        self.visit("ops")
        p.click('[data-ops-tab="cockpit"]')
        p.click(".cockpit-model-item")
        p.get_by_role("button", name="回复原会话", exact=True).click()
        p.fill("#cockpit-input", "仅预览合成消息，不发送。")
        p.click("#cockpit-send-btn")
        expect(p.locator("#confirm-action-title")).to_contain_text("回复原会话")
        self.capture("reply-preview")
        p.click("#confirm-action-cancel")
        expect(p.locator("#cockpit-send-btn")).to_be_focused()
        for width in (390, 320):
            p.set_viewport_size(dict(width=width, height=900))
            self.check_width(width, "cockpit")
        p.set_viewport_size(dict(width=1440, height=975))
        p.click('[data-ops-tab="bridge"]')
        self.check_width(1440, "bridge")
        assert not self.writes and not self.preview_posts, (self.writes, self.preview_posts)
        print("PASS navigation / task create preview + Escape / reply preview + cancel: 0 writes")
        self.check_integrated_views()
        self.visit("overview")
        expect(p.locator("#ov-kpi-quota")).to_have_text("部分可用")
        self.failure = OVERVIEW
        p.evaluate("loadV1Overview()")
        expect(p.locator("#ov-kpi-quota")).to_have_text("未知")
        expect(p.locator("#ov-kpi-running")).to_have_text("未知")
        expect(p.locator("#ov-kpi-approvals")).to_have_text("总量未知")
        expect(p.locator("#sync-status")).to_be_visible()
        self.capture("engine-offline")
        self.failure = ""
        self.data[OVERVIEW] = dict(tasks=[], pools=[], events=[])
        p.evaluate("loadV1Overview()")
        expect(p.locator("#ov-kpi-running")).to_have_text("0")
        expect(p.locator("#ov-kpi-quota")).to_have_text("未知")
        expect(p.locator("#sync-status")).to_be_hidden()
        print("PASS unavailable vs empty engine, stale quota cleared despite successful quota observation")
        self.visit("v1")
        p.click("#v1-create-btn")
        assert not self.writes
        p.click("#confirm-action-ok")
        expect(p.locator("#v1-objective")).to_have_value("")
        assert self.writes == [("POST", "/api/v1/engine/tasks")], self.writes
        print("PASS explicit confirmation: 1 synthetic task creation with CSRF, 0 dispatches")
        p.fill("#v1-objective", "模拟会话失效")
        p.click("#v1-create-btn")
        self.expired = True
        p.evaluate("loadV1Overview()")
        expect(p.locator("#workbench")).to_be_hidden()
        expect(p.locator("#unlock-card")).to_be_visible()
        expect(p.locator("#confirm-action-modal")).to_be_hidden()
        p.keyboard.press("Control+k")
        expect(p.locator("#cmd-dialog")).to_be_hidden()
        self.capture("session-expired")
        self.expired = False
        self.data["/api/hub/session"] = {}
        p.reload()
        expect(p.locator("#unlock-card")).to_be_visible()
        expect(p.locator("#workbench")).to_be_hidden()
        assert len(self.writes) == 1 and not self.errors, (self.writes, self.errors)
        print("PASS expiry clears confirmation, unknown auth stays locked; 0 page errors, 0 unexpected requests")

    def check_integrated_views(self):
        p = self.page
        self.visit("quota")
        quota = p.locator("#quota-groups")
        expect(quota.locator("dt")).to_have_text(["5 小时", "每周"])
        for snippet in ("派单额度未核验", "首次使用后再计算重置周期", "重置时间暂未提供", "仅供参考"):
            expect(quota).to_contain_text(snippet)
        self.visit("settings")
        expect(p.locator("#v2-ds-owner")).to_contain_text("执行身份仍待核验")
        expect(p.locator("#v2-ds-wake")).to_contain_text("自动唤醒已暂停")
        self.data[SETTINGS]["wallet_query"]["expires_at"] = time.time() - 10
        p.evaluate("loadDeepSeekSettings()")
        expect(p.locator("#v2-ds-owner")).to_be_empty()
        expect(p.locator("#v2-ds-query")).to_contain_text("已过期")
        print("PASS bound org heartbeat; wallet declaration distinct from execution; 5h before weekly/reset cues")

        self.visit("v1")
        p.locator("#v1-task-list button").last.click()
        p.select_option("#team-mode", "manual")
        p.click("#team-preview")
        expect(p.locator("#team-explain")).to_contain_text("不会自动替换")
        assert not self.preview_posts and not self.writes
        p.select_option("#team-mode", "weighted")
        p.evaluate("loadV1Overview()")
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_disabled()
        assert not self.preview_posts and not self.writes
        p.click("#team-preview")
        expect(p.locator("#team-roster")).to_contain_text("值班 Leader")
        p.locator("#team-weighted summary").click()
        p.set_viewport_size(dict(width=390, height=960))
        self.check_width(390, "weights")
        p.locator("#team-plan").scroll_into_view_if_needed()
        self.capture("team-plan-390")
        p.set_viewport_size(dict(width=1440, height=975))
        p.locator("#team-weights input").first.fill("20")
        p.keyboard.press("Tab")
        expect(p.locator("#team-save")).to_be_disabled()
        assert len(self.preview_posts) == 1
        p.click("#team-preview")
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_enabled()
        assert self.preview_posts[-1]["weights"]["gemini-neon"]["leader"] == 20
        p.fill("#team-conversation", "fixture-only")
        p.click("#v1-sel-dispatch-btn")
        expect(p.locator("#confirm-action-title")).to_contain_text("确认派发任务")
        p.click("#confirm-action-cancel")
        assert len(self.preview_posts) == 2 and not self.writes
        p.locator("#v1-task-list button").nth(1).click()
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_disabled()
        expect(p.locator("#team-conversation")).to_have_value("")
        p.click("#team-preview")
        expect(p.locator("#v1-sel-dispatch-btn")).to_have_text("预览独立复核")
        p.fill("#team-conversation", "fixture-review")
        p.click("#v1-sel-dispatch-btn")
        expect(p.locator("#confirm-action-details")).to_contain_text(TASKS[1]["verified_commit_sha"])
        TASKS[1]["updated_at"] = "fixture-rev-2"
        p.evaluate("loadV1Overview()")
        p.click("#confirm-action-ok")
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_disabled()
        expect(p.locator("#v1-notice")).to_contain_text("请重新预览")
        self.blocked = True
        p.click("#team-preview")
        expect(p.locator("#team-blocks")).to_contain_text("额度未就绪")
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_disabled()
        assert not self.writes and len(self.preview_posts) == 4, (self.writes, self.preview_posts)
        print("PASS 4 explicit CSRF plan previews; edits, polling, cancel, task change, stale QA, blocked: 0 writes")

        # Independent, fully intercepted rejection scenario; never reach a real dispatch service.
        self.blocked = False
        self.reject = True
        p.locator("#v1-task-list button").last.click()
        p.click("#team-preview")
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_enabled()
        p.fill("#team-conversation", "fixture-only")
        p.click("#v1-sel-dispatch-btn")
        p.click("#confirm-action-ok")
        expect(p.locator("#v1-notice")).to_contain_text("派发被拒绝 · 离线模拟：门禁拒绝")
        expect(p.locator("#v1-sel-dispatch-btn")).to_be_disabled()
        assert self.writes == [("POST", "/api/v1/engine/dispatch")]
        self.writes.clear()
        self.reject = False
        print("PASS separate synthetic HTTP 409 dispatch rejection: one explicit request, no fallback/retry")

    def check_width(self, width, view):
        excess = self.page.evaluate("document.documentElement.scrollWidth - innerWidth")
        if excess:
            print("OVERFLOW", width, view, excess, self.page.evaluate("""[...document.querySelectorAll('body *')]
                .filter(n=>n.getBoundingClientRect().right > innerWidth && n.offsetWidth)
                .slice(0, 10).map(n=>n.id || n.className)"""))
        assert not excess, (width, view, excess)


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--channel")
    args.add_argument("--shots", type=Path)
    opts = args.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=opts.channel, headless=True)
        print("Playwright", browser.version, "offline static fixture only")
        Fixture(browser, opts.shots).run()
        browser.close()
