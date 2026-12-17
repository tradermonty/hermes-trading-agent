"""Regression tests for the web app: key masking, the buy/sell guard on library documents, CHAT=0 making no model
calls, Today on an empty data folder, return windows, stale quotes, and the passphrase never printed.

Run from the repository root with the app's dependencies installed:  python -m pytest -q app/tests
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
HOME = Path(tempfile.mkdtemp(prefix="trading-app-test-"))
os.environ["TRADING_APP_HOME"] = str(HOME)
os.environ.pop("APP_PASS", None)
FMP = "fmpSECRETvalue123456"
FINVIZ = "finvizSECRETvalue987"
os.environ["FMP_API_KEY"] = FMP
os.environ["FINVIZ_API_KEY"] = FINVIZ
sys.path.insert(0, str(APP))

from aiohttp.test_utils import make_mocked_request  # noqa: E402

import library  # noqa: E402
import market  # noqa: E402
import server  # noqa: E402
import skillrun  # noqa: E402

RID = "20261216-120000-test-skill"


def _run(stdout: str, stderr: str, report: str, code: str = "1", rid: str = RID) -> Path:
    work = skillrun.RUNS / rid
    (work / "reports").mkdir(parents=True, exist_ok=True)
    (work / ".stdout").write_text(stdout)
    (work / ".stderr").write_text(stderr)
    (work / "reports" / "out.md").write_text(report)
    (work / ".exit").write_text(code)
    return work


def _call(handler, method: str, path: str, match: dict | None = None, body: bytes = b""):
    req = make_mocked_request(method, path, match_info=match or {}, app=server.web.Application())
    if body:
        async def read():
            return body
        req.read = read  # type: ignore[method-assign]
        req.json = lambda: asyncio.sleep(0, json.loads(body))  # type: ignore[method-assign]
    return asyncio.run(handler(req))


def test_finished_run_masks_keys_everywhere():
    _run(f"url https://x?apikey={FMP} done\nfinviz {FINVIZ}", f"error with {FMP}",
         f"# Report\nkey {FMP} and auth={FINVIZ}\n")
    out = skillrun.result(RID)
    assert FMP not in out and FINVIZ not in out and "***" in out
    doc = library.run_doc(RID)
    assert FMP not in doc["body"] and FINVIZ not in doc["body"]
    gists = json.dumps(library.catalog(FMP[:6]))
    assert FMP not in gists and FINVIZ not in gists


@pytest.mark.parametrize("fmt", ["", "md", "pdf"])
def test_run_report_with_trading_instruction_is_not_served(fmt):
    rid = "20261216-130000-buy-skill"
    _run("ok", "", "# Picks\n\nBuy XYZ now.\n", code="0", rid=rid)
    assert server.chat.Chat._blocked("Buy XYZ now."), "the guard itself must catch this phrase"
    r = _call(server.api_library_doc, "GET", f"/api/library/run/{rid}" + (f"?fmt={fmt}" if fmt else ""),
              {"kind": "run", "key": rid})
    if fmt:
        assert r.status == 422
    else:
        assert json.loads(r.body) == {"blocked": True}


def test_chat_off_refuses_attachments(monkeypatch):
    monkeypatch.setattr(server, "CHAT_ON", False)
    called = []
    import attachments
    async def fake_vision(*a, **k):
        called.append(1)
        return ""
    monkeypatch.setattr(attachments, "_read_image", fake_vision)
    body = json.dumps({"name": "a.png", "type": "image/png", "data": "iVBORw0KGgo="}).encode()
    r = _call(server.api_attach, "POST", "/api/attach", body=body)
    assert r.status == 404 and not called
    s = _call(server.api_settings, "GET", "/api/settings")
    assert json.loads(s.body)["chat"] is False


def test_today_market_works_on_an_empty_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "RUN", tmp_path)  # a folder nothing has touched
    monkeypatch.setattr(market, "DB", tmp_path / "market.db")
    server.setup_storage()  # what the server runs at start, with or without the chat
    r = _call(server.api_market, "GET", "/api/market")
    assert r.status == 200
    assert json.loads(r.body)["last_run"] is None


def _bars(sym: str, closes: list[float], days: list[str], price: float, quote_day: str, fetched: str):
    market.setup()
    with market.db() as c:
        c.execute("DELETE FROM bars WHERE symbol=?", (sym,))
        c.executemany("INSERT INTO bars VALUES(?,?,?)", [(sym, d, v) for d, v in zip(days, closes)])
        c.execute("INSERT OR REPLACE INTO quotes VALUES(?,?,?,?)", (sym, price, f"{quote_day}T20:00:00+00:00", fetched))


def _row(sym: str) -> dict:
    return next(q for q in market.snapshot() if q["symbol"] == sym)


DAYS = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]


def test_five_day_change_when_bars_trail_the_quote():
    sym = list(market.SYMBOLS)[0]
    _bars(sym, [100, 101, 102, 103, 104, 105], DAYS, 106, "2026-12-15", "2026-12-15T21:00:00+00:00")
    q = _row(sym)
    assert q["chg_1d_pct"] == round((106 / 105 - 1) * 100, 2)
    assert q["chg_5d_pct"] == round((106 / 101 - 1) * 100, 2)


def test_five_day_change_when_the_quote_day_has_a_bar():
    sym = list(market.SYMBOLS)[0]
    _bars(sym, [100, 101, 102, 103, 104, 105], DAYS, 105, "2026-12-14", "2026-12-15T21:00:00+00:00")
    q = _row(sym)
    assert q["chg_1d_pct"] == round((105 / 104 - 1) * 100, 2)
    assert q["chg_5d_pct"] == round((105 / 100 - 1) * 100, 2)


def test_quote_that_was_not_refreshed_is_marked_stale():
    a, b = list(market.SYMBOLS)[0], list(market.SYMBOLS)[1]
    _bars(a, [100, 101], DAYS[-2:], 101, "2026-12-14", "2026-12-16T21:00:00+00:00")
    _bars(b, [50, 51], DAYS[-2:], 51, "2026-12-11", "2026-12-15T21:00:00+00:00")
    quotes = {q["symbol"]: q for q in json.loads(_call(server.api_market, "GET", "/api/market").body)["quotes"]}
    assert quotes[a]["stale"] is False and quotes[b]["stale"] is True


def test_collection_with_no_quotes_marks_all_stale():
    a = list(market.SYMBOLS)[0]
    _bars(a, [100, 101], DAYS[-2:], 101, "2026-12-14", "2026-12-16T21:00:00+00:00")
    with market.db() as c:
        c.execute("INSERT OR REPLACE INTO runs VALUES(?,?,?,?,?)", ("2026-12-17-09h", "2026-12-17T14:00:00+00:00", 0, 0, 0))
    quotes = json.loads(_call(server.api_market, "GET", "/api/market").body)["quotes"]
    assert quotes and all(q["stale"] for q in quotes)


def test_run_sh_never_prints_the_passphrase():
    for ln in (APP / "run.sh").read_text().splitlines():
        if "echo" in ln:  # what is printed comes after echo; the value must never be part of it
            assert "APP_PASS" not in ln.split("echo", 1)[1], ln


@pytest.mark.parametrize("kind", ["report", "run"])
@pytest.mark.parametrize("fmt", ["", "md", "pdf"])
@pytest.mark.parametrize("line", [
    "**Buy XYZ now.**",
    "## Buy **XYZ** now.",
    "- `Buy XYZ now.`",
    "| Action | **Buy XYZ now.** |",
    "[Buy XYZ now.](https://example.org)",
    "## XYZを買って**ください**。",
])
def test_formatted_orders_blocked(kind, fmt, line):
    body = line + "\n" + "Research notes. " * 15
    if kind == "run":
        key = "20261216-150000-formatted"
        _run("ok", "", body, code="0", rid=key)
    else:
        key = str(library.save_report("Research", body))
    r = _call(server.api_library_doc, "GET", f"/api/library/{kind}/{key}?fmt={fmt}",
              {"kind": kind, "key": key})
    if fmt:
        assert r.status == 422
    else:
        assert json.loads(r.body) == {"blocked": True}


def test_library_title_guard_and_neutral_text():
    assert not server._blocked_document("## Research\n| Name | **XYZ** |\nDo not buy XYZ.")
    rid = library.save_report("**Buy XYZ now.**", "Research notes. " * 15)
    items = json.loads(_call(server.api_library, "GET", "/api/library").body)["items"]
    assert "XYZ" not in next(i["title"] for i in items if i["kind"] == "report" and i["id"] == rid)
