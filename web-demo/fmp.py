"""Financial Modeling Prep: US economic releases with actual / forecast / previous, earnings with EPS and revenue
against estimates, company profiles, and long daily price history.

The key comes from FMP_API_KEY in the environment and is never written to disk or logged.
Calls are capped per day (FMP_DAILY_LIMIT, default 300) and shared by every caller.
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone

import aiohttp

import market

BASE = "https://financialmodelingprep.com/stable/"
LIMIT = int(os.environ.get("FMP_DAILY_LIMIT", "300"))
SCHEMA = "CREATE TABLE IF NOT EXISTS fmp_calls(day TEXT PRIMARY KEY, n INTEGER)"

# US releases worth a trader's attention: FMP event name pattern -> (release, label, importance).
# Several FMP lines (MoM, YoY, core) of one release are shown together in one calendar row.
RELEASES = [
    (r"^Core Inflation Rate MoM", "CPI（消費者物価指数）", "コア前月比", "A"),
    (r"^Core Inflation Rate YoY", "CPI（消費者物価指数）", "コア前年比", "A"),
    (r"^Inflation Rate MoM", "CPI（消費者物価指数）", "前月比", "A"),
    (r"^Inflation Rate YoY", "CPI（消費者物価指数）", "前年比", "A"),
    (r"^Non Farm Payrolls", "雇用統計", "非農業部門雇用者数", "A"),
    (r"^Unemployment Rate", "雇用統計", "失業率", "A"),
    (r"^Average Hourly Earnings MoM", "雇用統計", "平均時給 前月比", "A"),
    (r"^Core PCE Price Index MoM", "PCE 物価指数", "コア前月比", "A"),
    (r"^Core PCE Price Index YoY", "PCE 物価指数", "コア前年比", "A"),
    (r"^PCE Price Index YoY", "PCE 物価指数", "前年比", "A"),
    (r"^GDP Growth Rate QoQ", "GDP", "前期比年率", "A"),
    (r"^Retail Sales MoM", "小売売上高", "前月比", "A"),
    (r"^Retail Sales Control Group MoM", "小売売上高", "コントロールグループ 前月比", "A"),
    (r"^ISM Manufacturing PMI", "ISM 製造業景況指数", "指数", "A"),
    (r"^ISM Services PMI", "ISM 非製造業景況指数", "指数", "A"),
    (r"^Producer Price Index MoM|^PPI MoM", "PPI（生産者物価指数）", "前月比", "B"),
    (r"^Core Producer Price Index MoM|^Core PPI MoM", "PPI（生産者物価指数）", "コア前月比", "B"),
    (r"^JOLTs Job Openings", "JOLTS 求人件数", "求人件数", "B"),
    (r"^Initial Jobless Claims", "新規失業保険申請件数", "件数", "B"),
    (r"^Michigan Consumer Sentiment", "ミシガン大学消費者信頼感指数", "指数", "B"),
    (r"^Durable Goods Orders MoM", "耐久財受注", "前月比", "B"),
    (r"^Housing Starts$|^Housing Starts \(", "住宅着工件数", "件数", "B"),
    (r"^NY Empire State Manufacturing Index", "NY 連銀製造業景況指数", "指数", "B"),
    (r"^Philadelphia Fed Manufacturing Index", "フィラデルフィア連銀製造業景況指数", "指数", "B"),
]


def key() -> str:
    k = os.environ.get("FMP_API_KEY", "")
    return "" if k.startswith("$") else k


def _budget() -> bool:
    day = date.today().isoformat()
    with market.db() as c:
        c.execute(SCHEMA)
        used = (c.execute("SELECT n FROM fmp_calls WHERE day=?", (day,)).fetchone() or [0])[0]
        if used >= LIMIT:
            return False
        c.execute("INSERT INTO fmp_calls VALUES(?,1) ON CONFLICT(day) DO UPDATE SET n=n+1", (day,))
    return True


async def get(s: aiohttp.ClientSession, path: str, **params) -> list | dict:
    if not key():
        raise RuntimeError("no FMP key")
    if not _budget():
        raise RuntimeError("daily FMP limit reached")
    async with s.get(BASE + path, params={**params, "apikey": key()}) as r:
        if r.status != 200:
            raise RuntimeError(f"FMP {path} HTTP {r.status}")  # never echo the URL: it carries the key
        return await r.json(content_type=None)


def _fmt(v, unit: str | None) -> str:
    if v is None:
        return "—"
    u = unit or ""
    if u == "K":
        return f"{v:,.0f}千"
    if u == "M":
        return f"{v:g}百万"
    return f"{v:g}{'%' if u == '%' else ''}"


def _et(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(market.NY)


async def macro(s: aiohttp.ClientSession, start: date, end: date) -> list[dict]:
    """One row per US release and day, with every known line's actual, forecast and previous."""
    rows = await get(s, "economic-calendar", **{"from": start.isoformat(), "to": end.isoformat()})
    groups: dict[tuple[str, str], dict] = {}
    for e in rows if isinstance(rows, list) else []:
        if e.get("country") != "US" or not e.get("date"):
            continue
        hit = next((r for r in RELEASES if re.search(r[0], e.get("event", ""))), None)
        if not hit:
            continue
        _, release, label, imp = hit
        at = _et(e["date"])
        g = groups.setdefault((release, at.date().isoformat()), {
            "kind": "macro", "name": release, "day": at.date().isoformat(), "time_et": at.strftime("%H:%M"),
            "period": (re.search(r"\((\w+)\)", e["event"]) or [None, ""])[1], "importance": imp,
            "source": "https://site.financialmodelingprep.com/developer/docs/stable/economic-calendar",
            "query": "US " + e["event"].split("(")[0].strip() + " report", "lines": []})
        if label in [x[0] for x in g["lines"]]:
            continue
        g["lines"].append((label, e.get("actual"), e.get("estimate"), e.get("previous"), e.get("unit")))
    out = []
    for g in groups.values():
        lines = g.pop("lines")
        if all(x[1] is not None for x in lines):
            g["result"] = "、".join(f"{lab} {_fmt(a, u)}（予想 {_fmt(est, u)}、前回 {_fmt(p, u)}）" for lab, a, est, p, u in lines)
        else:
            g["result"] = ""
            g["forecast"] = "、".join(f"{lab} 予想 {_fmt(est, u)}、前回 {_fmt(p, u)}" for lab, a, est, p, u in lines)
        out.append(g)
    return out


async def earnings(s: aiohttp.ClientSession, start: date, end: date) -> dict[str, dict]:
    """EPS and revenue, actual and estimate, keyed by "SYMBOL|YYYY-MM-DD"."""
    rows = await get(s, "earnings-calendar", **{"from": start.isoformat(), "to": end.isoformat()})
    return {f"{r['symbol']}|{r['date']}": r for r in rows if isinstance(r, dict) and r.get("symbol")}


def earnings_text(r: dict) -> tuple[str, str]:
    """(result, forecast) for one earnings row."""
    def money(v):
        return "—" if v is None else f"{v / 1e8:,.0f}億ドル"
    eps = f"EPS {r['epsActual']:g}ドル（予想 {r['epsEstimated']:g}）" if r.get("epsActual") is not None and r.get("epsEstimated") is not None else ""
    rev = f"売上高 {money(r.get('revenueActual'))}（予想 {money(r.get('revenueEstimated'))}）" if r.get("revenueActual") is not None else ""
    result = "、".join(x for x in (eps, rev) if x)
    fc = []
    if r.get("epsEstimated") is not None:
        fc.append(f"EPS 予想 {r['epsEstimated']:g}ドル")
    if r.get("revenueEstimated") is not None:
        fc.append(f"売上高 予想 {money(r['revenueEstimated'])}")
    return result, "、".join(fc)


async def eod(s: aiohttp.ClientSession, sym: str, start: str = "1990-01-01") -> list[tuple[str, float]]:
    """FMP returns about 5,000 rows per call, newest first, so walk back in pieces until the start is reached."""
    got: dict[str, float] = {}
    to = date.today()
    for _ in range(6):
        rows = await get(s, "historical-price-eod/light", symbol=sym, **{"from": start, "to": to.isoformat()})
        rows = [r for r in rows if isinstance(r, dict) and r.get("price") is not None
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(r.get("date", "")))] if isinstance(rows, list) else []
        if not rows:
            break
        got.update({r["date"]: float(r["price"]) for r in rows})
        first = min(r["date"] for r in rows)
        if first <= start or len(rows) < 1000:
            break
        to = date.fromisoformat(first) - timedelta(days=1)
    return sorted(got.items())


async def company(s: aiohttp.ClientSession, sym: str) -> dict:
    prof = (await get(s, "profile", symbol=sym) or [{}])[0]
    since = (date.today() - timedelta(days=400)).isoformat()
    past = await get(s, "earnings", symbol=sym, limit=6)
    keep = ("symbol", "companyName", "sector", "industry", "marketCap", "beta", "price", "changePercentage", "range",
            "averageVolume", "lastDividend", "exchange", "ipoDate")
    out = {k: prof.get(k) for k in keep if prof.get(k) is not None}
    out["description"] = (prof.get("description") or "")[:400]
    out["earnings"] = [{k: e.get(k) for k in ("date", "epsActual", "epsEstimated", "revenueActual", "revenueEstimated")}
                       for e in (past if isinstance(past, list) else []) if e.get("date", "") >= since][:6]
    return out


async def quote(s: aiohttp.ClientSession, sym: str) -> dict:
    """The regular-session quote and the latest extended-hours trade (pre-market or after-hours), times in New York."""
    def et(ts) -> str:
        return datetime.fromtimestamp(ts / (1000 if ts > 1e11 else 1), timezone.utc).astimezone(market.NY).strftime("%Y-%m-%d %H:%M") if ts else ""
    q = (await get(s, "quote", symbol=sym) or [{}])[0]
    out = {k: q.get(k) for k in ("symbol", "name", "price", "change", "changePercentage", "previousClose", "open",
                                 "dayLow", "dayHigh", "volume") if q.get(k) is not None}
    out["regular_quote_time_et"] = et(q.get("timestamp"))
    t = (await get(s, "aftermarket-trade", symbol=sym) or [{}])[0]
    if t.get("price") is not None and q.get("price"):
        out["extended_hours"] = {"last_trade": t["price"], "time_et": et(t.get("timestamp")),
                                 "vs_regular_close_pct": round((t["price"] / q["price"] - 1) * 100, 2)}
    return out
