"""Past prices for questions like "how did utilities do in 2008?".

Daily closes come from the same unofficial Yahoo Finance chart API as market.py, cached in market.db, so each
symbol is fetched at most once a day. Numbers are computed here, never by the model.
Sector SPDRs start in December 1998, so periods before that are not available for them.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone

import aiohttp

import fmp
import market

CHART = ("https://query1.finance.yahoo.com/v8/finance/chart/{}?period1={}&period2={}&interval=1d"
         "&events=div&includeAdjustedClose=true")
SCHEMA = "CREATE TABLE IF NOT EXISTS history(symbol TEXT PRIMARY KEY, fetched TEXT, rows TEXT)"
# Well-known US bear markets and sharp corrections, peak to trough on the S&P 500 close.
EPISODES = {
    "2000-2002 ドットコム崩壊": ("2000-03-24", "2002-10-09"),
    "2007-2009 金融危機": ("2007-10-09", "2009-03-09"),
    "2011 米国債格下げ": ("2011-04-29", "2011-10-03"),
    "2015-2016 中国ショック・原油安": ("2015-05-21", "2016-02-11"),
    "2018 年末の急落": ("2018-09-20", "2018-12-24"),
    "2020 コロナショック": ("2020-02-19", "2020-03-23"),
    "2022 利上げ局面の下落": ("2022-01-03", "2022-10-12"),
}
SYMBOL_DEADLINE = 45  # seconds for one symbol's history, cold
NAMES = {"^GSPC": "S&P 500", "^IXIC": "ナスダック総合", "^TNX": "米10年債利回り", "^VIX": "VIX",
         "XLU": "公益", "XLK": "テクノロジー", "XLF": "金融", "XLE": "エネルギー", "XLV": "ヘルスケア",
         "XLP": "生活必需品", "XLY": "一般消費財", "XLI": "資本財", "XLB": "素材", "XLRE": "不動産",
         "XLC": "通信", "TLT": "米長期国債ETF", "GLD": "金ETF"}


def _ok_symbol(sym: str) -> bool:
    return bool(re.fullmatch(r"\^?[A-Z][A-Z0-9.\-]{0,9}", sym))


async def closes(s: aiohttp.ClientSession, sym: str) -> list[tuple[str, float]]:
    """All daily closes since 1990, price only (dividends not included), cached for a day."""
    today = date.today().isoformat()
    with market.db() as c:
        c.execute(SCHEMA)
        row = c.execute("SELECT fetched, rows FROM history WHERE symbol=?", (sym,)).fetchone()
        if row and row["fetched"] == today:
            return [tuple(x) for x in json.loads(row["rows"])]
    out: list[tuple[str, float]] = []
    if fmp.key():  # FMP first: long, clean daily history
        try:
            out = await fmp.eod(s, sym)
        except Exception:  # noqa: BLE001 - fall back to Yahoo below
            out = []
    if len(out) < 20:
        url = CHART.format(sym, 631152000, int(datetime.now(timezone.utc).timestamp()))
        async with s.get(url, headers=market.UA) as r:
            r.raise_for_status()
            res = (await r.json())["chart"]["result"][0]
        raw = res["indicators"]["quote"][0]["close"]  # price only, like the S&P 500 index
        out = [(datetime.fromtimestamp(t, timezone.utc).date().isoformat(), round(v, 4))
               for t, v in zip(res["timestamp"], raw) if v is not None]
    with market.db() as c:
        c.execute("INSERT OR REPLACE INTO history VALUES(?,?,?)", (sym, today, json.dumps(out)))
    return out


def summarise(rows: list[tuple[str, float]], start: str, end: str, rate: bool = False) -> dict | None:
    part = [(d, v) for d, v in rows if start <= d <= end]
    if len(part) < 2:
        return None
    first, last = part[0], part[-1]
    hi = max(part, key=lambda x: x[1])
    lo = min(part, key=lambda x: x[1])
    peak, dd, dd_at = part[0], 0.0, part[0]
    for d, v in part:
        if v > peak[1]:
            peak = (d, v)
        draw = v / peak[1] - 1
        if draw < dd:
            dd, dd_at = draw, (d, v)
    out = {"from": first[0], "to": last[0], "start": first[1], "end": last[1],
           "high": {"date": hi[0], "value": hi[1]}, "low": {"date": lo[0], "value": lo[1]}}
    if rate:  # yields: report the change in percentage points, not percent
        out["change_pt"] = round(last[1] - first[1], 3)
    else:
        out["change_pct"] = round((last[1] / first[1] - 1) * 100, 2)
        out["max_drawdown_pct"] = round(dd * 100, 2)
        out["max_drawdown_low"] = dd_at[0]
    return out


async def _all_closes(symbols: list[str]) -> dict[str, list | Exception]:
    """Closes for each symbol, three at a time, each within SYMBOL_DEADLINE seconds."""
    sem = asyncio.Semaphore(3)

    async def one(s: aiohttp.ClientSession, sym: str) -> list | Exception:
        async with sem:
            try:
                return await asyncio.wait_for(closes(s, sym), SYMBOL_DEADLINE)
            except Exception as e:  # noqa: BLE001 - reported per symbol
                return e

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as s:
        got = await asyncio.gather(*(one(s, x) for x in symbols))
    return dict(zip(symbols, got))


async def compare(symbols: list[str], start: str, end: str) -> dict:
    out = {"period": {"from": start, "to": end}, "series": {}, "missing": []}
    fetched = await _all_closes(symbols)
    if True:
        for sym in symbols:
            rows = fetched[sym]
            if isinstance(rows, Exception):
                out["missing"].append(f"{sym}: {type(rows).__name__}")
                continue
            got = summarise(rows, start, end, rate=sym in ("^TNX", "^FVX", "^TYX", "^IRX"))
            if got is None:
                out["missing"].append(f"{sym}: no data in this period (first data {rows[0][0] if rows else 'none'})")
            else:
                out["series"][f"{sym} {NAMES.get(sym, '')}".strip()] = got
    base = next((v for k, v in out["series"].items() if k.startswith("^GSPC")), None)
    if base:
        for k, v in out["series"].items():
            if "change_pct" in v and not k.startswith("^GSPC"):
                v["vs_sp500_pt"] = round(v["change_pct"] - base["change_pct"], 2)
    return out


PERIODS = {"1m": 31, "3m": 92, "6m": 183, "1y": 366, "2y": 731, "5y": 1827, "10y": 3653}


def resolve(period: str = "", start: str = "", end: str = "", episode: str = "") -> tuple[str, str] | None:
    """(start, end) from an episode name, a period such as 6m, or explicit YYYY-MM-DD dates."""
    import re
    if episode:
        return EPISODES.get(episode)
    if period:
        days = PERIODS.get(period)
        if not days:
            return None
        today = date.today()
        return (today - timedelta(days=days)).isoformat(), today.isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", start or "") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", end or "") and start < end:
        return start, end
    return None


async def chart(symbols: list[str], start: str, end: str, points: int = 260) -> dict:
    """Daily closes for a chart, thinned to about `points` per series."""
    out = {"from": start, "to": end, "series": []}
    fetched = await _all_closes(symbols)
    if True:
        for sym in symbols:
            got = fetched[sym]
            rows = [] if isinstance(got, Exception) else [r for r in got if start <= r[0] <= end]
            if len(rows) < 2:
                continue
            step = max(1, -(-len(rows) // points))
            thin = rows[::step]
            if thin[-1] != rows[-1]:
                thin.append(rows[-1])
            out["series"].append({"symbol": sym, "name": NAMES.get(sym, ""), "points": thin})
    return out
