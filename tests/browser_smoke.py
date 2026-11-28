"""Run manually with Python + Playwright while tests.demo_server is on port 8766."""

from pathlib import Path
from playwright.sync_api import sync_playwright


def main():
    output = Path("artifacts")
    output.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("http://127.0.0.1:8766")
        page.get_by_text("实时连接", exact=True).wait_for()
        room = page.request.post("http://127.0.0.1:8766/api/rooms", data={"name": "团队工作台"}).json()
        page.evaluate("id => localStorage.setItem('orbit-room', id)", room["id"])
        page.reload()
        page.get_by_text("实时连接", exact=True).wait_for()
        page.get_by_text("今天，我们一起完成什么？", exact=True).wait_for()
        page.screenshot(path=str(output / "workbench-desktop.png"), full_page=True)
        page.locator("#settings-button").click()
        page.locator("#settings").wait_for(state="visible")
        assert page.locator("#agent-name").input_value() == "总管家"
        page.locator("#settings .close-dialog").click()
        page.locator("#prompt").fill("请并行生成图片、研究新闻、检查 GPU")
        page.locator("#send").click()
        page.locator("#messages .approve").wait_for()
        assert page.locator(".task-card").count() == 3
        page.screenshot(path=str(output / "workbench-approval.png"), full_page=True)
        page.reload()
        page.locator("#messages .approve").wait_for()
        page.locator("#messages .approve").click()
        page.locator("#messages").get_by_text("团队汇总", exact=True).wait_for()
        page.get_by_text("✓ 已同意", exact=True).wait_for()
        assert page.locator(".task-card.done").count() == 3
        page.locator(".task-card").first.click()
        page.locator("#task-detail").wait_for(state="visible")
        assert "执行记录" in page.locator("#detail-body").inner_text()
        page.locator("#task-detail .close-dialog").click()
        page.screenshot(path=str(output / "workbench-complete.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=str(output / "workbench-mobile.png"), full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.locator('.rail-button[data-view="tasks"]').click()
        page.locator(".board").wait_for(state="visible")
        page.screenshot(path=str(output / "workbench-mobile-tasks.png"), full_page=True)
        page.locator('.rail-button[data-view="needs"]').click()
        page.get_by_text("暂时没有需要你处理的操作", exact=True).wait_for()
        page.locator('.rail-button[data-view="chat"]').click()
        page.locator("#show-chats").click()
        page.locator("#chat-search").fill("研究员")
        assert page.locator("#agents .agent-item").count() == 1
        page.locator("#agents .agent-item").click()
        assert page.locator("#prompt").input_value() == "@researcher "
        assert not errors, errors
        browser.close()
    print(
        "Browser checks passed: settings, parallel cards, persisted approval, summary, task details, mobile layout."
    )


if __name__ == "__main__":
    main()
