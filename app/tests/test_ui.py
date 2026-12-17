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
        page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", intercept)
        page.clock.install()
        if chat:
            with page.expect_response("**/api/chat/hello"):
                page.goto("http://127.0.0.1/")
            page.wait_for_selector("#chat.on")
            page.wait_for_selector("#chatIn")
            assert "/api/chat" in requests
            assert "/api/chat/hello" in requests
            page.click("nav [data-tab=today]")
        else:
            page.goto("http://127.0.0.1/")
            page.wait_for_selector("#today.on")
            assert page.locator("#composer, #chat, nav [data-tab=chat]").count() == 0
            page.click("nav [data-tab=library]")
            page.click("nav [data-tab=today]")
            page.clock.fast_forward(35000)
        page.wait_for_selector("#mQuotes .qt")
        for q in quotes:
            row = page.locator("#mQuotes tr").filter(has_text=q["name"])
            assert q["as_of_ny"] in row.inner_text()
        if not chat:
            assert not any(p.startswith(("/api/chat", "/api/attach")) for p in requests)
        assert not errors
        browser.close()
