"""Formula, Markdown, streaming, CSP and small-screen regression acceptance."""

from uuid import uuid4

from playwright.sync_api import expect, sync_playwright


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1100})
        errors, blocked, failures = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "console", lambda msg: blocked.append(msg.text) if "Content Security Policy" in msg.text else None
        )
        page.on("requestfailed", lambda request: failures.append(request.url))
        base = "http://127.0.0.1:8766"
        room = page.request.post(base + "/api/rooms", data={"name": "公式验收" + uuid4().hex[:6]}).json()
        page.goto(base)
        page.get_by_text("实时连接", exact=True).wait_for()
        page.evaluate("id=>localStorage.setItem('orbit-room',id)", room["id"])
        page.reload()
        page.get_by_text("实时连接", exact=True).wait_for()
        page.locator("#prompt").fill("@manager __math_render_smoke__")
        page.locator("#send").click()
        page.locator(".message.streaming").wait_for()
        answer = page.locator("#messages .message:not(.user):not(.streaming) .message-content")
        expect(answer.locator(".katex")).to_have_count(4)
        expect(answer.locator("ol")).to_have_count(1)
        expect(answer.locator("ol > li")).to_have_count(3)
        expect(answer.locator(".math-fallback")).to_have_count(0)
        expect(answer).to_contain_text("1.3 分钱")
        assert "\\[" not in answer.inner_text()
        assert "\\times" not in answer.inner_text()
        assert not page.evaluate(
            "document.querySelector('.message-content .katex-display').getBoundingClientRect().height < 10"
        )
        page.screenshot(path="artifacts/math-answer-desktop.png", full_page=True)
        page.reload()
        expect(answer.locator(".katex")).to_have_count(4)
        # Exercise every delimiter, nested lists, literal code, currency and unsafe input.
        checks = page.evaluate(r"""() => {
          const render=text=>markdown(text);
          const all=render('行内 \\(x_1^2\\)、$y^2$。\n\n$$\\frac{1}{2}$$\n\n\\[z=3\\]');
          const code=render('`$x$` 和 `\\(y\\)`\n\n```tex\n\\[z\\]\n```');
          const nested=render('1. 第一项\n\n   继续说明\n\n   - 子项 $x$\n\n2. 第二项\n\n3. 第三项');
          const start=render('4. 第四项\n\n5. 第五项');
          const malicious=render('<img src=x onerror="window.pwned=1">\n\n[x](javascript:alert(1))\n\n\\(\\href{javascript:alert(1)}{x}\\)\n\n![x](http://example.invalid/x.png)');
          const invalid=render('\\(\\notARealCommand{<img onerror=1>}\\)');
          const currency=render('价格 $5 和 $10。');
          const incomplete=render('暂未完成 \\[x=');
          const table=render('| A | B |\n|---|---|\n| 1 | $x$ |');
          return {
            math:all.querySelectorAll('.katex').length,
            codeMath:code.querySelectorAll('.katex').length, literalCode:code.querySelector('pre').textContent,
            nested:nested.querySelectorAll('ol > li').length, nestedMath:nested.querySelectorAll('ul .katex').length,
            start:start.querySelector('ol').getAttribute('start'),
            unsafe:malicious.querySelectorAll('img,a,script').length,
            invalidFallback:invalid.querySelectorAll('.math-fallback').length,
            invalidTags:invalid.querySelectorAll('img').length,
            currency:currency.querySelectorAll('.katex').length,
            incomplete:incomplete.textContent,
            table:table.querySelectorAll('.table-scroll table .katex').length
          };
        }""")
        assert checks["math"] == 4, checks
        assert checks["codeMath"] == 0 and "\\[z\\]" in checks["literalCode"], checks
        assert checks["nested"] == 3 and checks["nestedMath"] == 1 and checks["start"] == "4", checks
        assert checks["unsafe"] == 0 and checks["invalidFallback"] == 1 and checks["invalidTags"] == 0, checks
        assert checks["currency"] == 0 and "x=" in checks["incomplete"] and checks["table"] == 1, checks
        # Long equations scroll inside the bubble instead of widening the page.
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path="artifacts/math-answer-mobile.png", full_page=True)
        overflow = page.evaluate(r"""() => {
          const target=document.querySelector('#messages .message:not(.user) .message-content');
          target.append(markdown('\\[' + 'x+'.repeat(150) + '1\\]'));
          const box=target.querySelector('.math-display:last-child');
          return {page:document.documentElement.scrollWidth>innerWidth+1,
                  formula:box.scrollWidth>box.clientWidth};
        }""")
        assert not overflow["page"] and overflow["formula"], overflow
        assert not errors and not blocked and not failures, (errors, blocked, failures)
        page.request.delete(base + f"/api/rooms/{room['id']}")
        browser.close()
    print("Math, numbering, code, streaming, security and mobile checks passed")


if __name__ == "__main__":
    main()
