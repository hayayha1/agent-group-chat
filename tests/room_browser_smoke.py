"""Icon accessibility and project deletion acceptance against the isolated demo server."""

from uuid import uuid4

from playwright.sync_api import expect, sync_playwright


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        base = "http://127.0.0.1:8766"
        suffix = uuid4().hex[:6]
        name, other_name = "删除验收" + suffix, "删除其他项目验收" + suffix
        room = page.request.post(base + "/api/rooms", data={"name": name}).json()
        other = page.request.post(base + "/api/rooms", data={"name": other_name}).json()
        page.goto(base)
        page.get_by_text("实时连接", exact=True).wait_for()
        page.evaluate("id=>localStorage.setItem('orbit-room',id)", room["id"])
        page.reload()
        page.get_by_text("实时连接", exact=True).wait_for()
        page.locator("#prompt").fill("@researcher 你好")
        page.locator("#send").click()
        row = page.locator("#messages .message.user").last
        expect(page.locator("#messages .message:not(.user):not(.streaming)")).to_have_count(1)
        row.hover()
        for label in ["复制消息", "编辑消息", "撤回消息"]:
            button = row.get_by_role("button", name=label, exact=True)
            expect(button).to_have_text("")
            expect(button.locator("svg use")).to_have_count(1)
        page.screenshot(path="artifacts/message-action-icons.png", full_page=True)
        page.get_by_role("button", name="删除项目对话：" + name, exact=True).click()
        expect(page.locator("#delete-room")).to_be_visible()
        expect(page.locator("#delete-room-name")).to_have_text(name)
        page.screenshot(path="artifacts/delete-project-dialog.png", full_page=True)
        page.locator("#delete-room").get_by_role("button", name="取消", exact=True).click()
        assert page.request.get(base + f"/api/rooms/{room['id']}/state").status == 200
        page.locator("#prompt").fill("保留草稿")
        page.get_by_role("button", name="删除项目对话：" + other_name, exact=True).click()
        page.locator("#delete-room-form button[type=submit]").click()
        expect(page.get_by_role("button", name="删除项目对话：" + other_name, exact=True)).to_have_count(0)
        expect(page.locator("#prompt")).to_have_value("保留草稿")
        assert page.evaluate("localStorage.getItem('orbit-room')") == room["id"]
        assert page.request.get(base + f"/api/rooms/{other['id']}/state").status == 404
        # Another tab observes the same deletion and switches away from the deleted conversation.
        second = context.new_page()
        second.goto(base)
        second.get_by_text("实时连接", exact=True).wait_for()
        page.get_by_role("button", name="删除项目对话：" + name, exact=True).click()
        page.locator("#delete-room-form button[type=submit]").click()
        expect(page.get_by_role("button", name="删除项目对话：" + name, exact=True)).to_have_count(0)
        expect(second.get_by_role("button", name="删除项目对话：" + name, exact=True)).to_have_count(0)
        expect(page.locator("#prompt")).to_have_value("")
        assert page.request.get(base + f"/api/rooms/{room['id']}/state").status == 404
        page.reload()
        page.get_by_text("实时连接", exact=True).wait_for()
        expect(page.get_by_role("button", name="删除项目对话：" + name, exact=True)).to_have_count(0)
        assert errors == [], errors
        browser.close()
    print("Icon actions and project deletion browser acceptance passed")


if __name__ == "__main__":
    main()
