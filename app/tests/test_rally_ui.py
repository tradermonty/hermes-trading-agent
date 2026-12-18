"""Exercise the real chat and results UI with local assets and intercepted APIs."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "static"


def _result(plan):
    dates = ["2026-12-15", "2026-12-16", "2026-12-17"]
    trade = dict(symbol="ABC", release=dates[0], entry=dates[1], exit=dates[2], forced=True,
                 entry_price=100, exit_price=90, pnl=990, return_pct=9.9)
    metrics = dict(cagr=8, max_dd=-2, sharpe=1, win_rate=100, trade_count=1,
                   expectancy=9.9, final_nav=100990, skipped=0,
                   peak_date=dates[0], trough_date=dates[1], recovery_date=dates[2])
    variants = [
        dict(id=f"FR-{i+1:02d}", rule="day" if i < 5 else "week", hold=hold,
             metrics=metrics, dates=dates, nav=[100000, 98000, 100990], dd=[0, -2, 0], trades=[trade])
        for i, hold in enumerate([3, 5, 10, 15, 20] * 2)
    ]
    meta = dict(valid=75, requested=75, excluded=0, last_session=dates[-1],
                skill_sha="test-skill", input_sha256="test-prices")
    return {**plan, "id": 1, "state": "done", "completed": 10, "failed": 0,
            "meta": meta, "variants": variants}


@pytest.mark.parametrize("width,lang", [(390, "ja"), (1366, "en")])
def test_rally_from_chat(width, lang):
    errors, plans, messages, requests = [], [], [], []
    available = dict(ready=True, requested=75, fmp=True, csv=False, earliest="2013-01-02", latest="2026-12-17")
    prompt = "Failed rally screenerでバックテストしてみて" if lang == "ja" else "Backtest Failed Rally"

    def intercept(route):
        req = route.request
        path = urlsplit(req.url).path
        if path in {"/", "/rally.css", "/rally.js", "/research.css", "/research.js"}:
            return route.fulfill(path=STATIC / (path[1:] or "index.html"))
        if path == "/api/settings":
            return route.fulfill(json=dict(lang=lang, chat=True, checks=False))
        if path == "/api/chat":
            if req.method == "POST":
                requests.append(req.post_data_json)
                messages.append(dict(role="user", text=req.post_data_json["text"]))
                if len(requests) > 1:
                    return route.fulfill(json=dict(ok=True))
                messages.append(dict(role="agent", text="Failed Rally", origin="rally", rally_id=0))
                return route.fulfill(json=dict(ok=True, rally_plan=True))
            return route.fulfill(json=dict(messages=messages, busy=False))
        if path == "/api/rally":
            if req.method == "POST":
                plans.append(req.post_data_json)
                return route.fulfill(json={"id": 1})
            return route.fulfill(json=dict(available=available, batches=[]))
        if path == "/api/rally/1":
            return route.fulfill(json=_result(plans[0]))
        route.fulfill(json={})

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, service_workers="block")
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", intercept)
        page.goto("http://127.0.0.1/")
        page.wait_for_selector("#chat.on")
        if width == 390:
            page.fill("#chatIn", "書きかけ")
            page.click("#rallyOpen")
            page.click("#rallyBack")
            assert page.input_value("#chatIn") == "書きかけ"

        page.fill("#chatIn", prompt)
        page.click("#chatSend")
        page.wait_for_selector("#rallyStart")
        assert messages[0]["text"] == prompt and not plans
        page.click("#rallyStart")
        page.wait_for_selector(".rr-plot svg")
        assert len(plans) == 1 and plans[0]["source"] == "FMP" and plans[0]["request_id"]
        assert "-2.00%" in page.inner_text(".rr-kpi")
        assert "NaN" not in page.inner_html(".rr-plot")
        page.locator(".rr-plot").press("ArrowLeft")
        tip = page.inner_text(".rr-tooltip")
        assert "FR-03" in tip and "FR-08" in tip and "%" in tip
        if width > 1000:
            chat, pane = page.locator("#composer").bounding_box(), page.locator("#research").bounding_box()
            assert chat["x"] + chat["width"] <= pane["x"]
        page.click(".rr-tabs [data-view=compare]")
        assert page.locator("[data-pin]").count() == 10
        page.click("[data-pin=FR-01]")
        page.click(".rr-tabs [data-view=chart]")
        page.click("[data-primary=FR-01]")
        page.click(".rr-tabs [data-view=report]")
        with page.expect_download() as download:
            page.click("[data-download]")
        html = download.value.path().read_text("utf-8")
        assert "FR-01" in html and "test-prices" in html and "<script" not in html
        page.click(".rr-tabs [data-view=trades]")
        assert "ABC" in page.inner_text("#rallyResults")
        page.click(".rr-tabs [data-view=chart]")
        page.click("[data-ask]")
        page.wait_for_selector("#rallyShow")
        assert "FR-01" in page.inner_text("#rallyShow")
        page.click("#rallyDetach")
        page.fill("#chatIn", "Other research")
        with page.expect_response(lambda resp: resp.url.endswith("/api/chat") and resp.request.method == "POST"):
            page.click("#chatSend")
        assert requests[1]["rally"] == dict(id=1, variants=["FR-01", "FR-03", "FR-08"])
        assert "rally" not in requests[2]
        assert not errors
        browser.close()
