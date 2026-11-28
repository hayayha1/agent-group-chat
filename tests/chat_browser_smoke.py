"""Regression: simple chat stays off the board, every mentioned agent answers, avatars stay at top."""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("http://127.0.0.1:8766")
        page.get_by_text("实时连接", exact=True).wait_for()
        room = page.request.post("http://127.0.0.1:8766/api/rooms", data={"name": "群聊与头像验证"}).json()
        page.evaluate("id => localStorage.setItem('orbit-room',id)", room["id"])
        page.reload()
        page.get_by_text("今天，我们一起完成什么？", exact=True).wait_for()

        def send(content):
            page.locator("#prompt").fill(content)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/messages")
            ) as response:
                page.locator("#send").click()
            assert response.value.status == 202
            return response.value.json()["task_id"]

        send("@所有人 你好")
        for id_ in ["manager", "artist", "researcher", "ops"]:
            page.locator(f'#messages .message[data-agent="{id_}"]:not(.streaming)').wait_for()
        expect(page.locator(".task-card")).to_have_count(0)
        expect(page.locator("#messages .message:not(.user)")).to_have_count(4)
        page.screenshot(path="artifacts/chat-all-members.png", full_page=True)
        run = send("@researcher 解释下rag")
        selector = f'#messages .message[data-task-id="{run}"]:not(.user):not(.streaming)'
        page.locator(selector).wait_for()
        expect(page.locator(".task-card")).to_have_count(0)

        def aligned():
            boxes = page.locator(selector).evaluate("""row => ({
                avatar: row.querySelector(':scope > .avatar').getBoundingClientRect().top,
                header: row.querySelector('.message-meta').getBoundingClientRect().top,
                bubble: row.querySelector('.message-content').getBoundingClientRect().height
            })""")
            assert abs(boxes["avatar"] - boxes["header"]) < 6, boxes
            assert boxes["bubble"] > 180, boxes

        aligned()
        page.screenshot(path="artifacts/chat-avatar-top-desktop.png", full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        aligned()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path="artifacts/chat-avatar-top-mobile.png", full_page=True)
        assert not errors, errors
        browser.close()
    print(
        "Chat regression passed: four independent replies, zero simple-chat cards, desktop/mobile avatar alignment."
    )


if __name__ == "__main__":
    Path("artifacts").mkdir(exist_ok=True)
    main()
