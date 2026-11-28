"""Browser acceptance for message actions, sticky recipients and scoped approval UI."""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1440, "height": 1100}, permissions=["clipboard-read", "clipboard-write"]
        )
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("http://127.0.0.1:8766")
        page.get_by_text("实时连接", exact=True).wait_for()
        room = page.request.post("http://127.0.0.1:8766/api/rooms", data={"name": "会话操作验收"}).json()
        page.evaluate("id=>localStorage.setItem('orbit-room',id)", room["id"])
        page.reload()
        page.get_by_text("今天，我们一起完成什么？", exact=True).wait_for()

        def send(text):
            page.locator("#prompt").fill(text)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/messages")
            ) as response:
                page.locator("#send").click()
            assert response.value.status == 202
            return response.value.json()["task_id"]

        def state():
            return page.request.get(f"http://127.0.0.1:8766/api/rooms/{room['id']}/state").json()

        send("@所有人 你好")
        expect(page.locator("#messages .message:not(.user):not(.streaming)")).to_have_count(4)
        expect(page.locator("#reply-audience")).to_contain_text("所有人")
        follow = send("再介绍一下")
        expect(page.locator("#messages .message:not(.user):not(.streaming)")).to_have_count(8)
        assert len([t for t in state()["tasks"] if t["parent_id"] == follow]) == 4
        send("@researcher 解释RAG")
        expect(page.locator("#reply-audience")).to_contain_text("研究员")
        run = send("举个例子")
        page.locator(f'#messages .message[data-task-id="{run}"]:not(.user):not(.streaming)').wait_for()
        original = next(m for m in state()["messages"] if m["task_id"] == run and m["sender_type"] == "user")
        row = page.locator(f'#messages .user[data-message-id="{original["id"]}"]')
        row.hover()
        row.get_by_role("button", name="复制消息", exact=True).click()
        assert page.evaluate("navigator.clipboard.readText()") == "举个例子"
        row.get_by_role("button", name="编辑消息", exact=True).click()
        page.locator("#edit-message-content").fill("解释一下向量数据库")
        with page.expect_response(
            lambda r: r.request.method == "PATCH" and "/api/messages/" in r.url
        ) as response:
            page.locator("#edit-message-form .primary").click()
        assert response.value.status == 200
        edited = response.value.json()
        new_run = edited["task_id"]
        page.locator(f'#messages .message[data-task-id="{new_run}"]:not(.user):not(.streaming)').wait_for()
        updated = page.locator(f'#messages .user[data-message-id="{original["id"]}"]')
        expect(updated).to_contain_text("已编辑")
        expect(updated).to_contain_text("解释一下向量数据库")
        updated.hover()
        page.screenshot(path="artifacts/conversation-edit-copy.png", full_page=True)
        updated.get_by_role("button", name="撤回消息", exact=True).click()
        page.get_by_text("你撤回了一条消息", exact=True).wait_for()
        expect(page.locator(f'#messages .message[data-task-id="{new_run}"]:not(.user)')).to_have_count(0)

        page.locator("#settings-button").click()
        page.locator("#edit-agent").select_option("ops")
        for mode in ["approve_for_me", "full_access", "ask_for_approval"]:
            page.locator("#permission-mode").select_option(mode)
            page.locator("#agent-form .primary").click()
            expect(page.locator("#settings")).not_to_be_visible()
            page.locator("#settings-button").click()
            expect(page.locator("#permission-mode")).to_have_value(mode)
        page.screenshot(path="artifacts/agent-permission-modes.png", full_page=True)
        page.locator("#settings .close-dialog").click()
        work = send("@manager 请并行生成图片、研究新闻、检查 GPU")
        page.locator("#messages .approve").wait_for()
        card = page.locator("#messages .approval-card").last
        card.locator(".approval-scope input").check()
        page.screenshot(path="artifacts/conversation-approval-scope.png", full_page=True)
        card.locator(".approve").click()
        page.locator(f'#messages .message[data-task-id="{work}"]').get_by_text(
            "团队汇总", exact=True
        ).wait_for()
        grants = page.request.get(f"http://127.0.0.1:8766/api/rooms/{room['id']}/permissions").json()
        assert len(grants) == 1 and grants[0]["agent_id"] == "ops" and grants[0]["tool_name"] == "run_shell"
        page.locator("#settings-button").click()
        page.locator("#edit-agent").select_option("ops")
        page.locator("#conversation-grants").get_by_text("run_shell", exact=True).wait_for()
        page.locator("#conversation-grants").get_by_role("button", name="撤销", exact=True).click()
        page.get_by_text("此成员在当前对话中没有额外免审批授权。", exact=True).wait_for()
        page.locator("#settings .close-dialog").click()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors, errors
        browser.close()
    print(
        "Conversation UI checks passed: sticky recipients, copy/edit/recall, three permission modes and revocable room-scoped approval."
    )


if __name__ == "__main__":
    Path("artifacts").mkdir(exist_ok=True)
    main()
