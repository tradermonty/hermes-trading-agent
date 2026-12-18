"""Saved Failed Rally results must survive failed reads without starting another run."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "static"


@pytest.mark.parametrize("lang,width", [("ja", 390), ("en", 1366)])
def test_reopen_saved_batch_after_bad_detail(lang, width):
    from test_rally_ui import _result

    plan = dict(start="2026-12-15", end="2026-12-17", source="FMP", cost_bps=5, borrow_pct=3)
    saved = dict(_result(plan), id=2, error=None)
    summary = {k: v for k, v in saved.items() if k != "variants"}
    queued = dict(summary, state="queued", completed=0, meta={})
    running = dict(queued, state="running", completed=4)
    failed = dict(queued, state="failed", error="coverage", variants=[])
    bad = [
        dict(body='{"id":2,"variants":[', content_type="application/json"),
        dict(body="<html>Unexpected page</html>", content_type="text/html"),
        dict(json={"error": "unavailable"}),
        dict(json=dict(saved, id=3)),
        dict(json=dict(saved, state="unknown")),
        dict(json=dict(saved, completed=None)),
        dict(json=dict(saved, variants=[])),
        dict(json=dict(saved, variants=[dict(v, nav=None) for v in saved["variants"]])),
    ]
    # Hold the first response until history has rendered. Reverse that order for
    # the last read, when an older history listing must not undo the newer status.
    details, histories, errors, calls = [], [], [], []
    messages = [dict(role="agent", text="Failed Rally #2", origin="rally", rally_id=2)]
    available = dict(ready=True, requested=75, fmp=True, csv=False,
                     earliest="2013-01-02", latest="2026-12-17")

    def intercept(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/" or path.endswith((".js", ".css")):
            return route.fulfill(path=STATIC / (path[1:] or "index.html"))
        if path == "/api/settings":
            return route.fulfill(json=dict(lang=lang, chat=True, checks=False))
        if path == "/api/chat":
            return route.fulfill(json=dict(messages=messages, busy=False))
        if path.startswith("/api/rally"):
            calls.append((req.method, path))
        if path == "/api/rally":
            histories.append(route)
            if len(histories) == 1:
                route.fulfill(json=dict(available=available, batches=[summary, {"error": "invalid"}]))
            return
        if path == "/api/rally/2":
            details.append(route)
            page.evaluate("n => window.detailCount = n", len(details))
            return
        route.fulfill(json={})

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, service_workers="block")
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", intercept)
        page.goto("http://127.0.0.1/")
        status = page.locator("#rallyStatus")
        selected = page.locator("#rallyHistory option:checked")
        link = page.locator('#chatLog [data-batch="2"]')
        retry = status.locator("button")

        def read(action=None):
            before = len(details)
            if action:
                action()
            # A request event fires before the interception callback receives the route.
            page.wait_for_function("n => window.detailCount > n", arg=before)
            assert len(details) == before + 1
            return details[-1]

        detail = read(link.click)
        selected.wait_for(state="attached")
        original = selected.text_content()
        assert "#2" in original and "FMP" in original and plan["start"] in original
        assert "undefined" not in page.text_content("#rallyHistory")
        for response in bad:
            detail.fulfill(status=200, **response)
            page.wait_for_function("""() => document.querySelector('#rallyStatus button') ||
                document.querySelector('#rallyStatus').textContent.includes('undefined') ||
                document.querySelector('.rr-plot svg')""")
            assert "undefined" not in status.inner_text()
            assert selected.text_content() == original
            assert page.input_value("#rallyHistory") == "2"
            assert not page.locator(".rr-plot svg").count()
            assert retry.is_visible()
            detail = read(retry.click)

        detail.fulfill(json=queued)
        playwright.expect(status).to_contain_text("0/10")
        read().fulfill(json=running)
        playwright.expect(status).to_contain_text("4/10")
        read().fulfill(json=saved)
        page.wait_for_selector(".rr-plot svg")
        assert selected.text_content() == original
        assert "-2.00%" in page.inner_text(".rr-kpi")

        # A genuine computation error is a valid payload, unlike a broken GET.
        page.click("#rallyBack")
        read(link.click).fulfill(json=failed)
        playwright.expect(status).to_contain_text("0/10")
        assert "SPY" in status.inner_text() and not retry.count()
        assert len(histories) == 2
        histories[-1].fulfill(json=dict(available=available, batches=[running, dict(summary, id=1)]))
        page.locator('#rallyHistory option[value="1"]').wait_for(state="attached")
        assert selected.text_content().endswith("失敗" if lang == "ja" else "Failed")
        assert "undefined" not in page.text_content("#research")
        assert all(method == "GET" and path in {"/api/rally", "/api/rally/2"} for method, path in calls)
        assert not errors
        browser.close()
