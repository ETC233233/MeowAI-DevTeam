"""Run from the repo root with Python and Playwright. See docs/RELEASE.md."""
from __future__ import annotations

import argparse
from pathlib import Path
import secrets
import shutil
import socket
import sys
import tempfile
from unittest.mock import patch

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


def check_stop_receipts(browser, output):
    # A real Hub, but no external runners. The adapter receipt is a scoped fixture.
    with isolated_hub() as (app, client, owner):
        engine = app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        tid = engine.create_task(actor="leader", objective="取消过程中应保留槽位")["task_id"]
        attempt = engine.dispatch_attempt(actor="leader", task_id=tid, dispatch_id="browser-stop",
                                          model="gemini-neon")["attempt"]
        ids = {k: attempt[k] for k in ("task_id", "attempt_id", "dispatch_id")}
        cred = engine.issue_runner_stop_credential(adapter_id="orchestrator", **ids)
        page, errors = new_page(browser, str(client.base_url).rstrip("/"))
        password = login(page, owner)
        find = page.locator
        expect(find("#summary")).to_contain_text("派发中")
        # Fixture events match the desktop adapter's durable receipt contract.
        for event_type, hint in (
            ("attempt.desktop_session_bound", "等待客户端接收任务提示"),
            ("attempt.desktop_prompt_accepted", "尚未确认执行进度"),
        ):
            with engine._tx() as conn:
                engine._append_event(conn, **ids, event_type=event_type, source="deepseek_adapter",
                                     payload_summary={"execution_status": event_type.removeprefix("attempt.")})
            find("#refresh").click()
            expect(find("#pipeline-hint")).to_contain_text(hint)
            expect(find("#summary")).to_contain_text("派发中")
            assert engine.get_attempt(ids["attempt_id"])["status"] == "DISPATCHING"
        engine.receive_client_report(**ids, report_id="browser-progress", event_type="PROGRESS")
        find("#refresh").click()
        expect(find("#pipeline-hint")).to_contain_text("AI 正在执行任务")
        stop = find("#release-attempt button")
        expect(stop).to_be_visible()
        stop.click()
        dialog = find("#release-dialog")
        expect(dialog).to_be_visible()
        find("#release-back").click()
        expect(dialog).to_be_hidden()
        assert not engine.get_attempt(ids["attempt_id"])["cancel_requested"]

        stop.click()
        dialog.locator("[name=owner_password]").fill("incorrect-owner-password")
        find("#release-confirm").click()
        expect(find("#release-error")).to_be_visible()
        assert not engine.get_attempt(ids["attempt_id"])["cancel_requested"]
        dialog.locator("[name=owner_password]").fill(password)
        find("#release-confirm").click()
        expect(dialog).to_be_hidden()
        expect(find("#notice")).to_contain_text("等待执行端确认")
        expect(find("#sync")).to_contain_text("已同步")
        assert engine.get_task(tid)["active_attempt_id"] == ids["attempt_id"]
        assert engine.get_pool_state("gemini")["in_use_slots"] == 1
        expect(find("#summary")).to_contain_text("等待停止")
        expect(find("#pipeline-hint")).to_contain_text("槽位仍被占用")
        expect(find("#tasks")).to_contain_text("等待停止")
        expect(find("#attempts")).to_contain_text("等待停止")
        expect(find("#dispatch")).to_be_hidden()
        page.reload()
        expect(find("#summary")).to_contain_text("等待停止")
        find("[data-view=clients]").click()
        expect(find("#client-cards")).to_contain_text("等待停止确认 · 取消过程中应保留槽位")
        screenshot(page, output, "waiting-stop")

        path = f'/api/v1/engine/attempts/{ids["attempt_id"]}/stop-confirmation'
        response = client.post(path, headers={"X-Meow-Adapter-Token": cred["adapter_token"]}, json={
            "dispatch_id": ids["dispatch_id"], "client_state": "RUNNING", "evidence_ref": "fixture://still-running"
        })
        response.raise_for_status()
        find("#refresh").click()
        expect(find("#sync")).to_contain_text("已同步")
        expect(find("#client-cards")).to_contain_text("等待停止确认 · 取消过程中应保留槽位")
        assert engine.get_pool_state("gemini")["in_use_slots"] == 1

        response = client.post(path, headers={"X-Meow-Adapter-Token": cred["adapter_token"]}, json={
            "dispatch_id": ids["dispatch_id"], "client_state": "STOPPED", "evidence_ref": "fixture://runner-exit"
        })
        response.raise_for_status()
        assert engine.get_pool_state("gemini")["in_use_slots"] == 0
        find("[data-view=board]").click()
        expect(find("#sync")).to_contain_text("已同步")
        expect(find("#summary")).to_contain_text("已取消")
        expect(find("#attempts")).to_contain_text("已取消")
        expect(find("#release-attempt button")).to_have_count(0)
        assert engine.get_task(tid)["active_attempt_id"] is None
        assert not errors, errors
        page.close()
        print("PASS Owner cancellation, rejected bad password, pending stop persists, only confirmed stop releases")


def check_approval_receipts(browser, output):
    with isolated_hub() as (app, client, owner):
        engine = app.state.v1_engine
        engine.set_pool_state(pool_id="gemini", availability="AVAILABLE", max_slots=1, ttl_seconds=600)
        tid = engine.create_task(actor="leader", objective="候选需要独立复核",
                                 repo_ref="fixture", base_sha="a"*40, verify_cmd_id="fixture")["task_id"]
        attempt = engine.dispatch_attempt(actor="leader", task_id=tid, dispatch_id="browser-approval",
                                          model="gemini-neon")["attempt"]
        aid = attempt["attempt_id"]
        sha = "b"*40
        evidence = "fixture://verification"
        engine.receive_client_report(task_id=tid, attempt_id=aid, dispatch_id="browser-approval",
                                     report_id="browser-submit", event_type="SUBMITTED", commit_sha=sha)
        engine.record_verification(actor="verifier", task_id=tid, attempt_id=aid, commit_sha=sha,
                                   verify_cmd_id="fixture", exit_code=0, evidence_ref=evidence, log_summary="passed")
        page, errors = new_page(browser, str(client.base_url).rstrip("/"))
        password = login(page, owner)
        find = page.locator
        find("[data-view=approval]").click()
        select = find("#candidates button").filter(has_text="候选需要独立复核")
        select.click()
        expect(find("#merge")).to_be_hidden(timeout=1500)
        expect(find("#merge-review")).to_contain_text("等待独立复核")
        assert not engine.list_approvals(task_id=tid)

        # The API/engine integration suite separately validates scoped reviewer attestations.
        # Simulate a verified review decision here to test UI handling, not reviewer identity.
        review = {"passed": True, "rejected": False, "started": True, "executor": None}
        with patch.object(engine, "review_constraints", return_value=review):
            find("#refresh").click()
            expect(find("#merge-review")).to_contain_text("独立复核已通过")
            expect(find("#merge")).to_be_visible()
            expect(find("#binding")).to_contain_text(evidence)
            expect(find("#binding")).to_contain_text(sha)
            find("#merge [name=reason]").fill("Owner fixture approval")
            find("#merge [name=owner_password]").fill(password)
            # Navigation and refresh must never submit approval implicitly.
            find("[data-view=board]").click()
            find("[data-view=approval]").click()
            expect(find("#merge [name=owner_password]")).to_be_empty()
            assert not engine.list_approvals(task_id=tid)
            # A lost detail read must close the approval form, not leave old credentials live.
            detail_route = f"**/api/v1/engine/tasks/{tid}"
            page.route(detail_route, lambda route: route.abort())
            find("#refresh").click()
            expect(find("#sync")).to_contain_text("同步失败")
            expect(find("#merge")).to_be_hidden()
            assert not engine.list_approvals(task_id=tid)
            page.unroute(detail_route)
            find("#refresh").click()
            expect(find("#merge")).to_be_visible()
            expect(find("#merge [name=owner_password]")).to_be_empty()

            # Hold an older, passing review detail response. A newer negative
            # review must win even if the older response arrives last.
            held = []
            def hold_detail(route):
                held.append((route, route.fetch()))
            page.route(detail_route, hold_detail, times=1)
            find("#refresh").click()
            for _ in range(100):
                if held:
                    break
                page.wait_for_timeout(20)
            assert held, "older detail request was not captured"
            review["rejected"] = True
            find("#refresh").click()
            expect(find("#merge-review")).to_contain_text("独立复核未通过")
            expect(find("#merge")).to_be_hidden()
            old_route, old_response = held.pop()
            old_route.fulfill(response=old_response)
            page.wait_for_timeout(100)
            expect(find("#merge-review")).to_contain_text("独立复核未通过")
            expect(find("#merge")).to_be_hidden()
            assert not engine.list_approvals(task_id=tid)

            review["rejected"] = False
            find("#refresh").click()
            expect(find("#merge")).to_be_visible()
            find("#merge [name=reason]").fill("Owner fixture approval")
            find("#merge [name=owner_password]").fill(password)
            # If the decision changes just before clicking, the preflight
            # checks the new negative verdict without submitting Owner creds.
            review["rejected"] = True
            posted = []
            def inspect_post(route):
                posted.append(route.request.method)
                route.continue_()
            page.route(detail_route + "/approve-merge", inspect_post)
            find("#merge button.primary").click()
            expect(find("#merge")).to_be_hidden()
            expect(find("#notice")).to_contain_text("独立复核未通过")
            assert not posted and not engine.list_approvals(task_id=tid)

            review["rejected"] = False
            find("#refresh").click()
            expect(find("#merge")).to_be_visible()
            find("#merge [name=reason]").fill("Owner fixture approval")
            find("#merge [name=owner_password]").fill(password)
            find("#merge button.primary").click()
            expect(find("#notice")).to_contain_text("已记录合并审批")
            assert posted == ["POST"]
            approvals = engine.list_approvals(task_id=tid)
            assert len(approvals) == 1 and approvals[0]["evidence_ref"] == evidence
            assert approvals[0]["commit_sha"] == sha and approvals[0]["attempt_id"] == aid
            expect(find("#merge")).to_be_hidden()
        assert not errors, errors
        page.close()
        print("PASS Approval independent review gate, detail recheck, navigation has no side effects, pinned approval receipt")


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
            check_stop_receipts(browser, args.screenshots)
            check_approval_receipts(browser, args.screenshots)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
