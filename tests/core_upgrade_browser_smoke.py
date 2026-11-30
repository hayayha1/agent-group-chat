"""Native UI acceptance against tests.demo_server; no external APIs."""

from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        base = "http://127.0.0.1:8766"
        page.goto(base)
        page.get_by_text("实时连接", exact=True).wait_for()
        # Cursor-aware mentions preserve both sides of a draft and Enter selects, not sends.
        prompt = page.locator("#prompt")
        prompt.fill("前文  后文")
        prompt.evaluate("(input)=>{input.focus();input.setSelectionRange(3,3)}")
        page.locator("#composer-mention").click()
        expect(page.locator("#mention-pop")).to_be_visible()
        prompt.press("ArrowDown")
        prompt.press("Enter")
        expect(prompt).to_have_value("前文 @manager  后文")
        prompt.fill("@research")
        expect(page.locator("#mention-pop [role=option]")).to_have_count(1)
        prompt.press("Tab")
        expect(prompt).to_have_value("@researcher ")
        prompt.fill("@")
        prompt.press("Escape")
        expect(page.locator("#mention-pop")).not_to_be_visible()
        prompt.fill("")
        # Packs, avatar and color persist through API and refresh.
        page.locator("#settings-button").click()
        page.locator("#add-agent").click()
        expect(page.locator("#agent-packs .pack")).to_have_count(6)
        page.locator("#agent-packs").get_by_role("button", name="产品经理", exact=False).click()
        expect(page.locator("#agent-name")).to_have_value("产品经理")
        expect(page.locator("#tool-options input[value=ask_clarification]")).to_be_checked()
        name = "产品经理" + uuid4().hex[:6]
        page.locator("#agent-name").fill(name)
        page.locator("#avatar-custom").fill("🦉")
        page.locator('#color-picks [aria-label="#ffe2ef"]').click()
        with page.expect_response(
            lambda r: r.url.endswith("/api/agents") and r.request.method == "POST"
        ) as saved:
            page.locator("#agent-form button[type=submit]").click()
        agent = saved.value.json()
        assert agent["avatar_key"] == "🦉" and agent["bubble_color"] == "#ffe2ef"
        # A separate isolated room for this test.
        response = page.request.post(
            base + "/api/rooms", data={"name": "升级验收", "agent_ids": ["manager", "ops", agent["id"]]}
        )
        room = response.json()
        page.reload()
        page.get_by_text("实时连接", exact=True).wait_for()
        page.evaluate("(id)=>selectRoom(id)", room["id"])
        page.wait_for_function("(id)=>room===id && socket?.readyState===1", arg=room["id"])
        # Enable tools explicitly for fixture tasks.
        for agent_id in ["manager", "ops"]:
            data = next(a for a in page.request.get(base + "/api/agents").json() if a["id"] == agent_id)
            data["permission_mode"] = "full_access"
            assert page.request.put(base + "/api/agents/" + agent_id, data=data).ok
        prompt.fill("@manager 创建文件并询问格式 __upgrade_clarify__")
        page.locator("#send").click()
        expect(page.locator(".clarification-card")).to_be_visible(timeout=10000)
        page.screenshot(path="artifacts/upgrade-clarification.png", full_page=True)
        page.locator(".clarification-card button").filter(has_text="JSON").click()
        expect(page.locator(".clarification-card")).to_contain_text("已回答：JSON")
        prompt.fill("@ops 执行命令 __upgrade_terminal__")
        page.locator("#send").click()
        page.wait_for_function("()=>state.tasks.some(t=>t.description.includes('__upgrade_terminal__'))")
        page.locator("#execution-details").click()
        expect(page.locator("#task-terminal")).to_contain_text("开始执行", timeout=10000)
        assert page.locator("#task-terminal script").count() == 0
        expect(page.locator("#detail-body")).to_contain_text("完成", timeout=10000)
        page.screenshot(path="artifacts/upgrade-terminal.png", full_page=True)
        page.locator("#task-detail .close-dialog").click()
        Path("data/browser-workspace/upgrade-diff.txt").write_text("before\n", encoding="utf-8")
        prompt.fill("@ops 修改文件 __upgrade_diff__")
        page.locator("#send").click()
        page.wait_for_function(
            "()=>state.tasks.some(t=>t.description.includes('__upgrade_diff__') && t.status==='done')"
        )
        diff_id = page.evaluate("state.tasks.find(t=>t.description.includes('__upgrade_diff__')).id")
        page.locator(f'.message.user[data-task-id="{diff_id}"] button[aria-label="查看执行过程"]').click()
        expect(page.locator(".joblog .tadd").last).to_contain_text("<img src=x onerror=alert(1)>after")
        assert page.locator(".joblog img").count() == 0
        page.locator(".joblog").scroll_into_view_if_needed()
        page.screenshot(path="artifacts/upgrade-diff.png", full_page=True)
        page.locator("#task-detail .close-dialog").click()
        prompt.fill("@manager 执行复杂任务 __upgrade_stop__")
        page.locator("#send").click()
        page.wait_for_function(
            "()=>state.tasks.some(t=>t.description.includes('__upgrade_stop__')&&t.status==='in_progress')"
        )
        expect(page.locator("#stop-generation, #detail-stop, .task-stop")).to_have_count(0)
        prompt.fill("@manager 停止")
        page.locator("#send").click()
        page.wait_for_function(
            "()=>state.tasks.some(t=>t.description.includes('__upgrade_stop__')&&t.status==='cancelled')"
        )
        # Custom avatar and tint rendered safely in a normal answer.
        prompt.fill("@" + agent["id"] + " 你好")
        page.locator("#send").click()
        expect(page.locator('.message[data-agent="' + agent["id"] + '"]')).to_be_visible()
        expect(page.locator('.message[data-agent="' + agent["id"] + '"] > .avatar')).to_have_text("🦉")
        assert (
            page.locator('.message[data-agent="' + agent["id"] + '"] .message-content').evaluate(
                "(n)=>getComputedStyle(n).backgroundColor"
            )
            == "rgb(255, 226, 239)"
        )
        page.set_viewport_size({"width": 390, "height": 844})
        prompt.fill("@")
        expect(page.locator("#mention-pop")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.screenshot(path="artifacts/upgrade-mobile.png", full_page=True)
        assert not errors, errors
        browser.close()
        print(
            "Upgrade UI acceptance passed: mentions, packs, appearance, clarification, terminal, diff, stop, mobile."
        )


if __name__ == "__main__":
    main()
