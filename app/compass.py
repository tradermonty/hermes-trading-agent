"""Market environment from the three public dashboards behind Monty Market Compass.

- FTD / distribution days: https://tradermonty.github.io/ftd-dd-dashboard/ (mock_data.js holds the
  latest window: index states, distribution-day counts, risk, rally day, last FTD)
- Uptrend Ratio and sectors: tradermonty/uptrend-dashboard, data/*.csv on GitHub
- Market Breadth (S&P 500 above the 200-day line): https://tradermonty.github.io/market-breadth-analysis/

Collected with the market loop, summarised the same way the Compass page reads it, and one summary per
data date is kept in market.db so the chat can say what changed. Research context, not a signal.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime, timezone

import aiohttp

import market

log = logging.getLogger("compass")
FTD = "https://tradermonty.github.io/ftd-dd-dashboard/mock_data.js"
BREADTH = "https://tradermonty.github.io/market-breadth-analysis/market_breadth_data.csv"
UPTREND = "https://raw.githubusercontent.com/tradermonty/uptrend-dashboard/main/data/uptrend_ratio_timeseries.csv"
SECTORS = "https://raw.githubusercontent.com/tradermonty/uptrend-dashboard/main/data/sector_summary.csv"
SOURCES = {"ftd_dd": "https://tradermonty.github.io/ftd-dd-dashboard/en/index.html",
           "uptrend": "https://uptrend-dashboard.streamlit.app",
           "breadth": "https://tradermonty.github.io/market-breadth-analysis/",
           "compass": "https://claude.ai/artifact/LH4UeTefEjtpP1AURU575u"}
STAGES = ["調整", "反発を試す", "確認待ち", "上昇を確認"]
STAGE = {"CORRECTION": 0, "RALLY_FAILED": 0, "NO_SIGNAL": 0, "FTD_INVALIDATED": 0, "RALLY_ATTEMPT": 1,
         "FTD_WINDOW": 2, "FTD_CONFIRMED": 3, "UPTREND_RESUMED": 3}
RISK = {"NORMAL": "通常", "CAUTION": "注意", "HIGH": "警戒", "SEVERE": "厳重警戒"}
SECTOR_JA = {"Healthcare": "ヘルスケア", "Consumer Defensive": "生活必需品", "Communication Services": "通信サービス",
             "Technology": "テクノロジー", "Real Estate": "不動産", "Consumer Cyclical": "一般消費財",
             "Industrials": "資本財", "Financial": "金融", "Basic Materials": "素材", "Utilities": "公益事業",
             "Energy": "エネルギー"}
SCHEMA = "CREATE TABLE IF NOT EXISTS compass(as_of TEXT PRIMARY KEY, fetched_at TEXT, summary TEXT);"


async def _get(s: aiohttp.ClientSession, url: str) -> str:
    async with s.get(url, headers=market.UA) as r:
        r.raise_for_status()
        raw = b""
        async for part in r.content.iter_chunked(65536):
            raw += part
            if len(raw) > 12_000_000:
                raise ValueError("response too large")
        return raw.decode("utf-8")


def _rows(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


def _f(v, scale: float = 1.0):  # noqa: ANN001
    try:
        return round(float(v) * scale, 2)
    except (TypeError, ValueError):
        return None


def _int(v):  # noqa: ANN001
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _day(v):  # noqa: ANN001
    """A YYYY-MM-DD date, or None: dashboard data is shown on the page and must not carry markup."""
    v = str(v or "")
    return v if len(v) == 10 and v[4] == "-" and v[7] == "-" and v.replace("-", "").isdigit() else None


def _index(I: dict) -> dict:  # noqa: N803
    s = I["series"]
    last = s[-1]
    active = [x["date"] for x in I.get("dd_days", [])
              if not x.get("invalidated_on") and (not x.get("expires_on") or x["expires_on"] > last["d"])]
    lf = I.get("last_ftd") or {}
    state = last.get("state") if last.get("state") in STAGE else "NO_SIGNAL"
    risk = last.get("risk") if last.get("risk") in RISK else "NORMAL"
    return {"date": _day(last.get("d")), "close": _f(last.get("c")), "pct": _f(last.get("pct")), "state": state,
            "stage": STAGE[state], "rally_day": _int(last.get("day")), "rally_start": _day(last.get("day1")),
            "dd_25": _int(last.get("d25")), "dd_5": _int(last.get("d5")), "risk": risk, "risk_ja": RISK[risk],
            "active_dd_days": [d for d in map(_day, active[-12:]) if d],
            "last_ftd": _day(lf.get("ftd_date")), "last_ftd_ended": _day(lf.get("end_date"))}


def summarise(ftd_js: str, breadth_csv: str, uptrend_csv: str, sectors_csv: str) -> dict:
    M = json.loads(ftd_js[ftd_js.index("{"):ftd_js.rindex("}") + 1])  # noqa: N806
    sp, nq = _index(M["indices"]["^GSPC"]), _index(M["indices"]["^IXIC"])
    br = _rows(breadth_csv)[-70:]
    up = [r for r in _rows(uptrend_csv) if r.get("worksheet") == "all"][-70:]
    sec = _rows(sectors_csv)
    b, bp, u, upr = br[-1], br[-2], up[-1], up[-2]
    breadth = {"date": b["Date"], "raw": _f(b["Breadth_Index_Raw"], 100), "ma8": _f(b["Breadth_Index_8MA"], 100),
               "ma200": _f(b["Breadth_Index_200MA"], 100), "bearish": b["Bearish_Signal"] == "True",
               "above": int(float(b.get("Above_Count_200") or 0)), "eligible": int(float(b.get("Eligible_Count_200") or 0)),
               "chg_pt": round((float(b["Breadth_Index_Raw"]) - float(bp["Breadth_Index_Raw"])) * 100, 1)}
    uptrend = {"date": u["date"], "ratio": _f(u["ratio"], 100), "ma10": _f(u["ma_10"], 100),
               "slope": _f(u["slope"], 100), "rising": u["trend"] == "up", "count": int(u["count"]), "total": int(u["total"]),
               "chg_pt": round((float(u["ratio"]) - float(upr["ratio"])) * 100, 1)}
    sectors = sorted(({"name": SECTOR_JA.get(r["Sector"], r["Sector"]), "ratio": _f(r["Ratio"], 100),
                       "ma10": _f(r["10MA"], 100), "rising": r["Trend"] == "Up", "as_of": r.get("As Of")} for r in sec),
                     key=lambda x: -(x["ratio"] or 0))
    stage = max(sp["stage"], nq["stage"])
    lead, lag = (("S&P 500", sp), ("NASDAQ", nq)) if sp["stage"] >= nq["stage"] else (("NASDAQ", nq), ("S&P 500", sp))
    worst = max(("NORMAL", "CAUTION", "HIGH", "SEVERE").index(x["risk"]) if x["risk"] in RISK else 0 for x in (sp, nq))
    risk = ("NORMAL", "CAUTION", "HIGH", "SEVERE")[worst]
    q1 = ("上昇を確認。ただし売り圧力が強い" if risk in ("HIGH", "SEVERE") else "上昇を確認") if stage == 3 else \
        ("まだ。確認待ち" if stage == 2 else "まだ。反発を試し中" if stage == 1 else "いいえ。調整中")
    q2 = "はい。増加中" if uptrend["rising"] else ("まだ下向き。反発の兆し" if uptrend["ratio"] > uptrend["ma10"] else "いいえ。減少中")
    q3 = ("多いが、警戒サイン中" if breadth["raw"] >= 50 else "少ない。警戒サイン中") if breadth["bearish"] else \
        ("はい。多い" if breadth["raw"] >= 50 else "半分以下")
    conditions = [{"name": "力強い上昇日（FTD）が出る", "met": stage == 3},
                  {"name": "短期の10日平均が上を向く", "met": uptrend["rising"]},
                  {"name": "中長期の警戒サインが消える", "met": not breadth["bearish"]}]
    lag_ja = ["調整中", "反発を試し中", "確認待ち"]
    heavy = risk in ("HIGH", "SEVERE")
    if stage == 3 and sp["stage"] != nq["stage"]:
        headline = (f"{lead[0]}は上昇を確認済み。ただし売り圧力が強く、{lag[0]}は{lag_ja[lag[1]['stage']]}。" if heavy
                    else f"{lead[0]}のFTDで上昇を確認。{lag[0]}は{lag_ja[lag[1]['stage']]}。")
    elif stage == 3:
        headline = "上昇は確認済み。ただし売り圧力が強い。" if heavy else "上昇トレンドを確認。"
    elif stage == 2:
        headline = f"反発{lead[1]['rally_day']}日目。上昇の確認はまだ。"
    elif stage == 1:
        headline = f"反発{lead[1]['rally_day']}日目。まだ試し段階。"
    else:
        headline = "調整局面。下げ止まり待ち。"
    return {"as_of": M.get("as_of") or sp["date"], "headline": headline, "sp500": sp, "nasdaq": nq, "stage": stage, "stage_ja": STAGES[stage],
            "stages": STAGES, "selling_pressure": risk, "selling_pressure_ja": RISK[risk],
            "questions": [{"q": "下げ止まった？", "a": q1, "tone": "good" if stage == 3 and risk not in ("HIGH", "SEVERE") else "warn" if stage else "bad"},
                          {"q": "上昇に乗る銘柄は増えている？", "a": q2, "tone": "good" if uptrend["rising"] else "warn" if uptrend["ratio"] > uptrend["ma10"] else "bad"},
                          {"q": "上昇基調を保つ銘柄は多い？", "a": q3, "tone": "warn" if breadth["bearish"] and breadth["raw"] >= 50 else "bad" if breadth["bearish"] else "good" if breadth["raw"] >= 50 else "warn"}],
            "uptrend": uptrend, "breadth": breadth, "conditions": conditions,
            "conditions_met": sum(c["met"] for c in conditions), "sectors": sectors,
            "sectors_rising": sum(s["rising"] for s in sectors),
            "uptrend_series": [{"d": r["date"], "r": _f(r["ratio"], 100), "m": _f(r["ma_10"], 100)} for r in up[-65:]],
            "breadth_series": [{"d": r["Date"], "raw": _f(r["Breadth_Index_Raw"], 100), "m8": _f(r["Breadth_Index_8MA"], 100),
                                "m200": _f(r["Breadth_Index_200MA"], 100)} for r in br[-65:]],
            "sources": SOURCES, "note": "Research context from public dashboards; not a trading signal."}


async def refresh() -> dict | None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        try:
            parts = [await _get(s, u) for u in (FTD, BREADTH, UPTREND, SECTORS)]
        except Exception as e:  # noqa: BLE001
            log.warning("compass sources unavailable: %s", type(e).__name__)
            return None
    summary = summarise(*parts)
    with market.db() as c:
        c.execute(SCHEMA)
        c.execute("INSERT OR REPLACE INTO compass VALUES(?,?,?)",
                  (summary["as_of"], market.iso(datetime.now(timezone.utc)), json.dumps(summary, ensure_ascii=False)))
    log.info("compass: as of %s, stage %s, conditions %s/3", summary["as_of"], summary["stage_ja"], summary["conditions_met"])
    return summary


def latest(n: int = 1) -> list[dict]:
    with market.db() as c:
        c.execute(SCHEMA)
        rows = c.execute("SELECT summary, fetched_at FROM compass ORDER BY as_of DESC LIMIT ?", (n,)).fetchall()
    return [json.loads(r["summary"]) | {"fetched_at": r["fetched_at"]} for r in rows]


def brief(s: dict) -> str:
    """Short Japanese text of the environment, for notes and the chat."""
    sp, nq, u, b = s["sp500"], s["nasdaq"], s["uptrend"], s["breadth"]
    return "\n".join([
        f"相場環境（{s['as_of']} 時点、出典 FTD/DD・Uptrend・Breadth の公開ダッシュボード）",
        f"- まとめ: {s['headline']}",
        f"- 局面: {s['stage_ja']}。S&P 500 は {STAGES[sp['stage']]}（{sp['state']}、反発{sp['rally_day']}日目）、"
        f"NASDAQ は {STAGES[nq['stage']]}（{nq['state']}、反発{nq['rally_day']}日目）",
        f"- ディストリビューション・デー（25日）: S&P 500 {sp['dd_25']} 日、NASDAQ {nq['dd_25']} 日。売り圧力 {s['selling_pressure_ja']}",
        f"- 直近の FTD: S&P 500 {sp['last_ftd'] or 'なし'}、NASDAQ {nq['last_ftd'] or 'なし'}",
        f"- Uptrend Ratio: {u['ratio']}%（前日比 {u['chg_pt']:+}pt、10日平均 {u['ma10']}%、{'上向き' if u['rising'] else '下向き'}）{u['date']}",
        f"- Breadth（200日線より上）: {b['raw']}%（前日比 {b['chg_pt']:+}pt、8日平均 {b['ma8']}%、200日平均 {b['ma200']}%、"
        f"警戒サイン {'点灯' if b['bearish'] else 'なし'}）{b['date']}",
        f"- 強気に変わる3条件: {s['conditions_met']}/3 達成（" + "、".join(
            f"{c['name']}{'○' if c['met'] else '×'}" for c in s["conditions"]) + "）",
        f"- 上向きのセクター {s['sectors_rising']}/{len(s['sectors'])}: " + "、".join(
            f"{x['name']} {x['ratio']}%{'↑' if x['rising'] else '↓'}" for x in s["sectors"]),
    ])
