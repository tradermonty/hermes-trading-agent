"""Mobile UI against intercepted API responses. No server or external requests."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
INDEX = Path(__file__).resolve().parents[1] / "static" / "index.html"


@pytest.mark.parametrize("chat", [False, True])
def test_mobile_startup_and_quote_times(chat):
    requests, errors = [], []
    quotes = [
        dict(name=name, group="Index", stale=True, price=123.45, chg_1d_pct=1, chg_5d_pct=2, as_of_ny=stamp)
        for name, stamp in [("ABC", "2026-12-01 15:00 ET"), ("DEF", "2026-12-02 16:00 ET")]
    ]
    data = {
        "/api/settings": {"lang": "en", "chat": chat, "checks": False},
        "/api/market": {"quotes": quotes, "source": "Test", "news": [], "notes": []},
        "/api/today": {"session": {"status": "ok"}},
        "/api/calendar": {"events": []},
        "/api/library": {"items": []},
        "/api/chat": {"messages": [], "busy": False},
    }

    def intercept(route):
        path = urlsplit(route.request.url).path
        requests.append(path)
        if path == "/":
            route.fulfill(path=INDEX, content_type="text/html")
        else:
            route.fulfill(json=data.get(path, {}))

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(has_touch=True, viewport={"width": 390, "height": 844}, service_workers="block")
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", intercept)
        page.clock.install()
        if chat:
            with page.expect_response("**/api/chat"):
                page.goto("http://127.0.0.1/")
            page.wait_for_selector("#chat.on")
            page.wait_for_selector("#chatIn")
            assert "/api/chat" in requests
            assert "/api/chat/hello" in requests
            box = page.locator("#chatIn")
            box.fill("相談")
            box.press("Enter")
            assert box.input_value() == "相談\n"
            jump = page.get_by_role("button", name="Jump to latest message")
            assert page.locator("#chatBottom").is_hidden()
            messages = [{"role": "agent", "text": f"Message {i}"} for i in range(40)]
            page.evaluate("messages => renderChat({messages})", messages)
            page.evaluate("scrollTo(0, 200)")
            jump.wait_for()
            messages.append({"role": "agent", "text": "Latest"})
            page.evaluate("messages => renderChat({messages})", messages)
            assert page.evaluate("scrollY") == 200
            box.fill("line\n" * 6)
            page.wait_for_function("document.querySelector('#composer').offsetHeight > 120")
            jump.tap()
            page.wait_for_selector("#chatBottom", state="hidden")
            assert page.evaluate("document.documentElement.scrollHeight - innerHeight - scrollY") <= 1
            assert page.evaluate("""document.querySelector('#chatLog').getBoundingClientRect().bottom
                                    <= document.querySelector('#composer').getBoundingClientRect().top""")
            assert box.input_value() == "line\n" * 6
            page.evaluate("scrollTo(0, 200)")
            jump.wait_for()
            page.click("nav [data-tab=today]")
            assert page.locator("#chatBottom").is_hidden()
        else:
            page.goto("http://127.0.0.1/")
            page.wait_for_selector("#today.on")
            assert page.locator("#composer, #chat, nav [data-tab=chat]").count() == 0
            page.click("nav [data-tab=library]")
            page.click("nav [data-tab=today]")
            page.clock.fast_forward(35000)
        tabs = page.locator("nav button").evaluate_all("buttons => buttons.map(b => b.dataset.tab)")
        assert tabs == (["chat"] if chat else []) + ["today", "review", "library"]
        page.wait_for_selector("#mQuotes .qt")
        for q in quotes:
            row = page.locator("#mQuotes tr").filter(has_text=q["name"])
            assert q["as_of_ny"] in row.inner_text()
        if not chat:
            assert not any(p.startswith(("/api/chat", "/api/attach")) for p in requests)
        assert not errors
        browser.close()


def test_chat_keyboard():
    sent = []

    def intercept(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/":
            route.fulfill(path=INDEX, content_type="text/html")
        elif path == "/api/settings":
            route.fulfill(json={"lang": "ja", "chat": True, "checks": False})
        elif path == "/api/chat":
            if req.method == "POST":
                sent.append(req.post_data_json["text"])
            route.fulfill(json={"messages": [], "busy": False})
        else:
            route.fulfill(json={})

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(service_workers="block")
        page.route("**/*", intercept)
        page.goto("http://127.0.0.1/")
        page.wait_for_selector("#chat.on")
        box = page.locator("#chatIn")
        box.fill("今日")
        for flag in [{"isComposing": True}, {"keyCode": 229}, {"repeat": True}]:
            box.dispatch_event("keydown", {"key": "Enter", **flag})
            assert box.input_value() == "今日"
        box.press("Shift+Enter")
        box.press_sequentially("SPY")
        assert box.input_value() == "今日\nSPY"
        for key in ["Enter", "Control+Enter", "Meta+Enter"]:
            if key != "Enter":
                box.fill(key)
            with page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/api/chat")):
                box.press(key)
            assert box.input_value() == ""
        assert sent == ["今日\nSPY", "Control+Enter", "Meta+Enter"]
        browser.close()
