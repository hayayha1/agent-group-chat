"""Next-stage UI acceptance against the isolated Mock service."""

from pathlib import Path
import subprocess
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright


def main():
    base = "http://127.0.0.1:8766"
    suffix = uuid4().hex[:6]
    root = Path("data") / ("next-smoke-repo-" + suffix)
    root.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init")
    git("config", "user.name", "Mock Test")
    git("config", "user.email", "mock@test")
    (root / "code.txt").write_text("before\n", encoding="utf-8")
    git("add", "code.txt")
    git("commit", "-m", "fixture")
    folder = root / ".skills" / "review"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: review\ndescription: Browser skill\n---\nReview actual files.", encoding="utf-8"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(base)
        page.get_by_text("实时连接", exact=True).wait_for()
        # Create the room through the visible workspace-binding form.
        page.locator("#add-room").click()
        page.locator("#room-name").fill("仓库验收" + suffix)
        page.locator("#room-workspace").fill(str(root.resolve()))
        with page.expect_response(
            lambda r: r.url.endswith("/api/rooms") and r.request.method == "POST"
        ) as saved:
            page.locator("#room-form button[type=submit]").click()
        room = saved.value.json()
        room_id = room["id"]
        assert room["workspace_path"] == str(root.resolve())
        expect(page.locator("#repo-button")).to_be_visible()
        page.locator("#settings-button").click()
        page.locator("#edit-agent").select_option("manager")
        page.locator("#reasoning-effort").select_option("high")
        page.locator("#agent-form button[type=submit]").click()
        assert (
            next(a for a in page.request.get(base + "/api/agents").json() if a["id"] == "manager")[
                "reasoning_effort"
            ]
            == "high"
        )
        # Pending clarification in a different room must appear without switching rooms.
        other = page.request.post(
            base + "/api/rooms", data={"name": "其他项目" + suffix, "agent_ids": ["manager"]}
        ).json()
        page.request.post(
            base + "/api/rooms/" + other["id"] + "/messages",
            data={"content": "创建文件前询问 __upgrade_clarify__"},
        )
        expect(page.locator("#approval-count")).to_be_visible(timeout=10000)
        page.locator(".rail-button[data-view=needs]").click()
        target_group = page.locator(".global-needs-group").filter(has_text="其他项目" + suffix)
        expect(target_group).to_be_visible()
        page.screenshot(path="artifacts/next-stage-needs.png", full_page=True)
        target_group.get_by_role("button", name="JSON", exact=True).click()
        expect(target_group).not_to_be_visible(timeout=10000)
        page.locator(".rail-button[data-view=chat]").click()
        # Lazy skill picker inserts an explicit slash command.
        page.locator("#skills-button").click()
        page.get_by_role("button", name="review Browser skill", exact=True).click()
        expect(page.locator("#prompt")).to_have_value("/review ")
        page.locator("#prompt").fill("/review __next_skill__")
        page.locator("#send").click()
        page.locator("#messages").get_by_text("技能使用完成", exact=True).wait_for()
        # Snapshot and restore use the visible Git dialog with confirmation.
        page.locator("#repo-button").click()
        page.get_by_role("button", name="创建安全快照", exact=True).click()
        page.get_by_role("button", name="回滚至此快照", exact=True).first.wait_for()
        (root / "code.txt").write_text("after\n", encoding="utf-8")
        with page.expect_response(lambda r: r.url.endswith("/git/restore")):
            page.get_by_role("button", name="回滚至此快照", exact=True).first.click()
        assert (root / "code.txt").read_text() == "before\n"
        page.screenshot(path="artifacts/next-stage-git.png", full_page=True)
        page.locator("dialog[open] button[aria-label=关闭]").click()
        # Quiet manual trigger run creates task/log state without a chat message.
        before = len(page.request.get(base + "/api/rooms/" + room_id + "/state").json()["messages"])
        page.locator("#triggers-button").click()
        page.get_by_label("触发器名称", exact=True).fill("静默巡检")
        page.get_by_label("触发指令", exact=True).fill("__next_quiet__")
        with page.expect_response(
            lambda r: r.url.endswith("/triggers") and r.request.method == "POST"
        ) as saved:
            page.get_by_role("button", name="创建触发器", exact=True).click()
        trigger = saved.value.json()
        page.get_by_role("button", name="立即试跑", exact=True).click()
        page.wait_for_function(
            "async ({base,roomId})=>(await (await fetch(base+'/api/rooms/'+roomId+'/triggers')).json()).some(t=>t.last_status==='done')",
            arg={"base": base, "roomId": room_id},
        )
        assert len(page.request.get(base + "/api/rooms/" + room_id + "/state").json()["messages"]) == before
        page.locator("dialog[open] button[aria-label=关闭]").click()
        page.locator("#triggers-button").click()
        expect(page.locator(".trigger-card")).to_contain_text("[NO_ACTION]")
        page.screenshot(path="artifacts/next-stage-triggers.png", full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.screenshot(path="artifacts/next-stage-mobile.png", full_page=True)
        page.locator("dialog[open] button[aria-label=关闭]").click()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.request.patch(
            base + "/api/rooms/" + room_id + "/triggers/" + trigger["id"], data={"enabled": False}
        )
        assert not errors, errors
        browser.close()
    print(
        "Next-stage browser acceptance passed: global inbox, reasoning, repository binding, skills, Git restore, quiet trigger and mobile."
    )


if __name__ == "__main__":
    main()
