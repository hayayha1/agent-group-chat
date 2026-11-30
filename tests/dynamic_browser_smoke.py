"""Acceptance for custom agents, configured rooms, attachments and web search."""

from uuid import uuid4

from playwright.sync_api import expect, sync_playwright


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1100})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        base = "http://127.0.0.1:8766"
        suffix = uuid4().hex[:6]
        name, room_name = "翻译员" + suffix, "自定义小组" + suffix
        page.goto(base)
        page.get_by_text("实时连接", exact=True).wait_for()
        page.locator("#settings-button").click()
        page.locator("#add-agent").click()
        page.locator("#agent-name").fill(name)
        page.locator("#agent-role").fill("翻译和校对")
        page.locator("#system-prompt").fill("你是专业翻译员，帮助解释和翻译用户资料。")
        page.locator("#model").fill("mock-custom")
        page.locator("#api-key").fill("not-a-real-secret")
        with page.expect_response(
            lambda r: r.url.endswith("/api/agents") and r.request.method == "POST"
        ) as response:
            page.locator("#agent-form .primary").click()
        assert response.value.status == 201
        custom = response.value.json()
        expect(page.locator("#settings")).not_to_be_visible()
        expect(page.locator("#agents")).to_contain_text(name)
        page.locator("#add-room").click()
        page.locator("#room-name").fill(room_name)
        for checkbox in page.locator("#room-members input").all():
            checkbox.set_checked(checkbox.get_attribute("value") in {"manager", custom["id"]})
        page.locator("#room-audience").select_option(custom["id"])
        page.locator("#room-instructions").fill("全部回复使用中文，必要时解释依据。")
        page.screenshot(path="artifacts/custom-room-configuration.png", full_page=True)
        with page.expect_response(
            lambda r: r.url.endswith("/api/rooms") and r.request.method == "POST"
        ) as response:
            page.locator("#room-form .primary").click()
        room = response.value.json()
        expect(page.locator("#team-presence .presence-pill")).to_have_count(2)
        expect(page.locator("#reply-audience")).to_contain_text(name)
        page.locator("#prompt").fill("你好")
        page.locator("#send").click()
        expect(page.locator("#messages .message:not(.user):not(.streaming)")).to_have_count(1)
        expect(page.locator("#messages .message:not(.user) .message-meta strong")).to_have_text(name)
        page.locator("#prompt").fill("@所有人 你好")
        page.locator("#send").click()
        expect(page.locator("#messages .message:not(.user):not(.streaming)")).to_have_count(3)
        # Upload a file and verify the model really reads it via the file tool.
        page.locator("#file-upload").set_input_files(
            {
                "name": "测试资料.txt",
                "mimeType": "text/plain",
                "buffer": "资料中记录：项目代号为青竹。".encode(),
            }
        )
        expect(page.locator("#pending-attachments")).to_contain_text("测试资料.txt")
        page.locator("#prompt").fill("@manager 请总结附件")
        page.locator("#send").click()
        page.locator("#messages").get_by_text("附件摘要：资料中记录：项目代号为青竹。", exact=True).wait_for()
        expect(page.locator("#pending-attachments .attachment-chip")).to_have_count(0)
        expect(page.locator("#messages a.attachment-chip")).to_have_count(1)
        page.screenshot(path="artifacts/uploaded-file-conversation.png", full_page=True)
        page.locator("#settings-button").click()
        page.locator("#search-settings-button").click()
        page.locator("#search-provider").select_option("bing_rss")
        page.locator("#search-form .primary").click()
        expect(page.locator("#search-settings")).not_to_be_visible()
        page.locator("#settings .close-dialog").click()
        page.locator("#web-search-toggle").click()
        expect(page.locator("#web-search-toggle")).to_have_attribute("aria-pressed", "true")
        page.locator("#prompt").fill("@manager 查询今天新闻")
        page.locator("#send").click()
        page.locator('#messages a[href="https://example.com/source"]').wait_for()
        expect(page.locator("#web-search-toggle")).to_have_attribute("aria-pressed", "false")
        page.screenshot(path="artifacts/web-search-conversation.png", full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert not page.evaluate("document.documentElement.scrollWidth > innerWidth+1")
        page.screenshot(path="artifacts/custom-agent-mobile.png", full_page=True)
        page.set_viewport_size({"width": 1440, "height": 1100})
        page.locator("#settings-button").click()
        page.locator("#edit-agent").select_option(custom["id"])
        expect(page.locator("#delete-agent")).to_be_visible()
        page.locator("#delete-agent").click()
        page.locator("#confirm-delete-agent").click()
        expect(page.locator("#delete-agent-dialog")).not_to_be_visible()
        expect(page.locator("#team-presence .presence-pill")).to_have_count(1)
        assert custom["id"] not in [a["id"] for a in page.request.get(base + "/api/agents").json()]
        assert page.request.get(base + f"/api/rooms/{room['id']}/state").json()["messages"]
        assert errors == [], errors
        page.request.delete(base + f"/api/rooms/{room['id']}")
        browser.close()
    print("Custom agents, session configuration, file upload/read, web search and mobile checks passed")


if __name__ == "__main__":
    main()
