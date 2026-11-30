"""Browser acceptance of upgrade features against the isolated tests.demo_server fixture."""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    output = Path("artifacts")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("http://127.0.0.1:8766")
        page.get_by_text("实时连接", exact=True).wait_for()
        room = page.request.post(
            "http://127.0.0.1:8766/api/rooms",
            data={"name": "升级功能验证", "agent_ids": ["manager", "artist", "researcher", "ops"]},
        ).json()
        page.evaluate("id => localStorage.setItem('orbit-room',id)", room["id"])
        page.reload()
        page.get_by_text("今天，我们一起完成什么？", exact=True).wait_for()

        def send(text):
            page.locator("#prompt").fill(text)
            with page.expect_response(
                lambda response: response.request.method == "POST" and response.url.endswith("/messages")
            ) as response:
                page.locator("#send").click()
            assert response.value.status == 202
            return response.value.json()["task_id"]

        greeting = send("你好")
        page.locator(f'#messages .message[data-task-id="{greeting}"]:not(.user)').get_by_text(
            "你好", exact=True
        ).wait_for()
        expect(page.locator(".task-card")).to_have_count(0)

        first, second = send("并发 A"), send("并发 B")
        expect(page.locator(".message.streaming")).to_have_count(2)
        assert "并发 A" in page.locator("#stream-" + first).inner_text()
        assert "并发 B" not in page.locator("#stream-" + first).inner_text()
        assert "并发 B" in page.locator("#stream-" + second).inner_text()
        assert "并发 A" not in page.locator("#stream-" + second).inner_text()
        page.locator("#messages").get_by_text("并发 A：完成", exact=True).wait_for()
        page.locator("#messages").get_by_text("并发 B：完成", exact=True).wait_for()
        expect(page.locator(".task-card")).to_have_count(0)

        page.locator(".mention-all").click()
        expect(page.locator("#prompt")).to_have_value("@所有人 ")
        send("@所有人 请分别调研三家供应商并整理对比报告")
        expect(page.locator(".sticky-note")).to_have_count(4)
        page.locator(".check-step.in_progress").first.wait_for()
        page.screenshot(path=str(output / "upgrade-checklist-progress.png"), full_page=True)
        for agent in ["manager", "artist", "researcher", "ops"]:
            page.locator("#messages").get_by_text(agent + "-result", exact=True).wait_for()
        expect(page.locator(".sticky-note.done")).to_have_count(4)
        expect(page.locator(".sticky-note .check-step.done")).to_have_count(8)
        expect(page.locator(".note-progress").filter(has_text="2/2")).to_have_count(4)
        page.screenshot(path=str(output / "upgrade-checklist-complete.png"), full_page=True)

        page.locator("#settings-button").click()
        page.locator("#edit-agent").select_option("artist")
        page.locator("#image-base-url").fill("https://images.example.com/v1")
        page.locator("#image-api-key").fill("fake-browser-key")
        page.locator("#image-model").fill("image-model-test")
        page.locator("#agent-form .primary").click()
        expect(page.locator("#settings")).not_to_be_visible()
        page.locator("#settings-button").click()
        expect(page.locator("#image-base-url")).to_have_value("https://images.example.com/v1")
        expect(page.locator("#image-api-key")).to_have_value("")
        page.locator("#settings .close-dialog").click()

        command = send("/compact")
        page.locator(f'#messages .message[data-task-id="{command}"]').get_by_text(
            "已压缩历史对话，保留最近原文。", exact=True
        ).wait_for()
        expect(page.locator(".task-card")).to_have_count(4)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator('.rail-button[data-view="tasks"]').click()
        page.screenshot(path=str(output / "upgrade-checklist-mobile.png"), full_page=True)
        assert not errors, errors
        browser.close()
    print(
        "Upgrade browser checks passed: hidden greetings, concurrent streams, @all, checklist transitions, image settings, /compact, mobile."
    )


if __name__ == "__main__":
    main()
