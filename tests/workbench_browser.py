"""Run from the repo root with Python and Playwright. See docs/RELEASE.md."""
from __future__ import annotations

import argparse
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loopback_hub import isolated_hub
from test_launcher import running_launcher


def new_page(browser, origin):
    page = browser.new_page(viewport={"width": 1366, "height": 900}, locale="zh-CN")
    page.set_default_timeout(7000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def only_fixture(route):
        if route.request.url.startswith(origin + "/"):
            route.continue_()
        else:
            errors.append("Unexpected external request")
            route.abort()

    page.route("**/*", only_fixture)
    page.goto(origin)
    return page, errors


def screenshot(page, output, name):
    if output:
        page.screenshot(path=output / f"{name}.png", full_page=True)


def login(page, owner):
    password = secrets.token_urlsafe(20)
    expect(page.locator("#password-login-btn")).to_be_enabled()
    page.locator("#workbench-password").fill(password)
    page.locator("#setup-token").fill(owner)
    page.locator("#password-login-btn").click()
    expect(page.locator("#sync")).to_contain_text("已同步")
    return password


def check_board(browser, output):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
        state = Path(folder) / "app"
        with running_launcher(state, port) as (client, _, _):
            origin = str(client.base_url).rstrip("/")
            page, errors = new_page(browser, origin)
            find = page.locator
            password = login(page, (state / "owner_token.local.txt").read_text().strip())
            expect(find("#local-mode")).to_be_visible()
            expect(find("#composer [name=model]")).to_be_hidden()
            expect(find("#tasks")).to_contain_text("第一项任务")
            find("#composer [name=objective]").fill("核对新工作台的任务记录")
            find("#composer [name=repo_ref]").fill("MeowAI")
            def lose_response(route):
                assert route.fetch().status == 201
                route.abort()

            page.route("**/api/v1/engine/tasks", lose_response, times=1)
            find("#create").click()
            expect(find("#notice")).to_contain_text("服务不可达")
            expect(find("#tasks")).to_contain_text("核对新工作台")
            assert "核对新工作台" not in page.evaluate("sessionStorage.getItem('meow.registration')")
            page.reload()
            expect(find("#sync")).to_contain_text("已同步")
            find("#composer [name=objective]").fill("核对新工作台的任务记录")
            find("#composer [name=repo_ref]").fill("MeowAI")
            find("#create").click()
            expect(find("#notice")).to_contain_text("已找回原任务")
            expect(find("#tasks .task")).to_have_count(1)
            expect(find("#dispatch")).to_be_hidden()
            find("#edit summary").click()
            find("#editor [name=objective]").fill("确认任务可搜索，重新登录后记录仍在")
            find("#editor [name=acceptance_criteria]").fill("搜索仓库名能找到任务\n刷新后仍可编辑")
            # Overview can succeed while the selected task endpoint is unreachable.
            # Old details/actions must not be presented as fresh. A draft survives.
            detail_route = "**/api/v1/engine/tasks/*"
            page.route(detail_route, lambda route: route.abort())
            find("#refresh").click()
            expect(find("#empty")).to_contain_text("任务详情同步失败")
            expect(find("#detail")).to_be_hidden(timeout=1500)
            expect(find("#sync")).to_contain_text("同步失败")
            page.unroute(detail_route)
            find("#refresh").click()
            expect(find("#sync")).to_contain_text("已同步")
            expect(find("#detail")).to_be_visible()
            expect(find("#editor [name=objective]")).to_have_value("确认任务可搜索，重新登录后记录仍在")
            find("#save").click()
            expect(find("#notice")).to_contain_text("已保存")
            expect(find("#tasks")).to_contain_text("重新登录")
            find("#search").fill("无匹配目标")
            expect(find("#tasks")).to_contain_text("未找到")
            find("#search").fill("MeowAI")
            expect(find("#tasks")).to_contain_text("重新登录")
            page.reload()
            expect(find("#tasks")).to_contain_text("重新登录")
            expect(find("#summary")).to_contain_text("重新登录")
            expect(find("#sync")).to_contain_text("已同步")
            screenshot(page, output, "local-board")
            find("#local-help").click()
            expect(find("#connection-guide")).to_be_visible()
            expect(find("#messages")).to_be_hidden()
            page.set_viewport_size({"width": 390, "height": 844})
            for view in ["clients", "approval", "settings", "board"]:
                find(f"[data-view={view}]").click()
                expect(find("#sync")).to_contain_text("已同步")
                assert page.evaluate("document.documentElement.scrollWidth") <= 390, view
            find("#logout").click()
            expect(find("#password-login-btn")).to_be_enabled()
            find("#workbench-password").fill(password)
            find("#password-login-btn").click()
            expect(find("#tasks")).to_contain_text("重新登录")
            screenshot(page, output, "mobile-board")
            assert not errors, errors
            page.close()
            print("PASS local CLI, login, new task, edit, search, reload, four mobile views and re-login")


def check_cockpit(browser, output):
    with isolated_hub() as (app, client, owner):
        profile = {"client_app":"chatgpt", "model_id":"gpt-6.2-sol", "session_id":"browser-test-session"}
        auth = {"Authorization": f"Bearer {owner}"}
        base = "/api/v1/cockpit/mcp"
        token = client.post(base + "/bindings", headers=auth, json=profile).raise_for_status().json()["mcp_token"]
        member = {"Authorization": f"Bearer {token}"}
        client.post(base + "/heartbeat", headers=member, json=profile).raise_for_status()
        client.post(base + "/message", headers=member, json={
            **profile, "role": "assistant", "content": "已完成离线检查。",
            "progress_summary": "核对了 3 条会话记录。",
        }).raise_for_status()
        page, errors = new_page(browser, str(client.base_url).rstrip("/"))
        login(page, owner)
        find = page.locator
        expect(find("#local-mode")).to_be_hidden()
        kind = find("#composer [name=kind]")
        expect(kind).to_have_value("repo_scan")
        find("#composer [name=mode]").select_option("code")
        expect(kind).to_have_value("bugfix")
        find("#composer [name=mode]").select_option("readonly")
        find("#options summary").click()
        kind.select_option("integration")
        find("#composer [name=repo_ref]").fill("demo")
        expect(kind).to_have_value("integration")
        find("#composer [name=objective]").fill("核对会话摘要")
        find("#create").click()
        expect(find("#dispatch [name=kind]")).to_have_value("integration")
        expect(find("#tasks")).to_contain_text("核对会话摘要")
        assert not app.state.v1_engine.list_attempts()
        page.reload()
        expect(find("#dispatch [name=kind]")).to_have_value("integration")
        find("[data-view=clients]").click()
        find("#messages summary").click()
        find("#chat-model").select_option(profile["model_id"])
        find("#read-chat").click()
        feed = find("#feed")
        expect(feed).to_contain_text("已完成离线检查")
        expect(feed).not_to_contain_text("核对了 3 条")
        toggle = find("#cockpit-progress-toggle")
        toggle.check()
        expect(feed).to_contain_text("核对了 3 条")
        expect(feed).to_contain_text("已完成离线检查")
        screenshot(page, output, "client-summary")
        toggle.uncheck()
        expect(feed).not_to_contain_text("核对了 3 条")
        find("#chat-model").select_option("gemini-neon")
        expect(toggle).to_be_disabled()
        expect(feed).to_be_empty()
        find("[data-view=board]").click()
        page.context.set_offline(True)
        find("#refresh").click()
        expect(find("#sync")).to_contain_text("同步失败")
        page.context.set_offline(False)
        find("#refresh").click()
        expect(find("#sync")).to_contain_text("已同步")
        # Register-and-dispatch must stop after registration if its detail is unreadable.
        detail_route = "**/api/v1/engine/tasks/*"
        page.route(detail_route, lambda route: route.abort())
        attempts_to_dispatch = []
        def block_preview(route):
            attempts_to_dispatch.append(route.request.url)
            route.abort()
        page.route("**/api/v1/engine/team/preview", block_preview)
        find("#composer [name=objective]").fill("核对建单后详情暂不可达")
        find("#composer [name=model]").select_option("gemini-neon")
        find("#create").click()
        expect(find("#notice")).to_contain_text("本次未派发")
        expect(find("#tasks")).to_contain_text("核对建单后详情暂不可达")
        expect(find("#sync")).to_contain_text("同步失败")
        assert not attempts_to_dispatch and not app.state.v1_engine.list_attempts()
        page.unroute(detail_route)
        find("#refresh").click()
        expect(find("#summary")).to_contain_text("核对建单后详情暂不可达")
        expect(find("#sync")).to_contain_text("已同步")
        assert not errors, errors
        page.close()
        print("PASS assisted mode, no implicit dispatch, MCP summary, no dispatch on missing details, reconnect")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--chromium", default=shutil.which("chromium"))
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium)
        try:
            check_board(browser, args.screenshots)
            check_cockpit(browser, args.screenshots)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
