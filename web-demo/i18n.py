"""The app's language (ja or en) and the English labels for data the server stores in Japanese.

One setting for the whole app: the demo has one operator, and the agent's own messages
(notes, opening questions, scheduled results) are written in it.
Stored data keeps the language it was written in; only labels are translated when read.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

RUN = Path(os.environ.get("TRADING_DEMO_HOME", Path.home() / ".trading-demo"))
SETTINGS = RUN / "settings.json"
LANGS = ("ja", "en")


def lang() -> str:
    try:
        v = json.loads(SETTINGS.read_text("utf-8")).get("lang")
    except (OSError, ValueError):
        v = None
    return v if v in LANGS else "ja"


def set_lang(v: str) -> str:
    if v not in LANGS:
        raise ValueError(v)
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps({"lang": v}), "utf-8")
    tmp.replace(SETTINGS)
    return v


# --- market quotes ---
QUOTE_GROUPS = {"指数": "Indexes", "金利・為替・商品": "Rates, FX & commodities", "セクター": "Sectors"}
QUOTE_NAMES = {"^IXIC": "Nasdaq Composite", "^DJI": "Dow Jones", "^RUT": "Russell 2000", "^VIX": "VIX",
               "^TNX": "US 10-year yield", "DX-Y.NYB": "Dollar index", "JPY=X": "USD/JPY", "CL=F": "WTI crude",
               "GC=F": "Gold", "BTC-USD": "Bitcoin", "XLK": "Technology", "XLC": "Communication", "XLY": "Consumer disc.",
               "XLF": "Financials", "XLI": "Industrials", "XLV": "Health care", "XLE": "Energy", "XLB": "Materials",
               "XLP": "Consumer staples", "XLU": "Utilities", "XLRE": "Real estate"}


CHART_NAMES = QUOTE_NAMES | {"^GSPC": "S&P 500", "TLT": "Long Treasuries ETF", "GLD": "Gold ETF"}


def chart(d: dict) -> dict:
    """Chart legend names in English (history.NAMES is Japanese)."""
    return d | {"series": [x | {"name": CHART_NAMES.get(x.get("symbol"), x.get("name", ""))}
                           for x in d.get("series", [])]}


def quotes(rows: list[dict]) -> list[dict]:
    return [q | {"name": QUOTE_NAMES.get(q.get("symbol"), q.get("name")),
                 "group": QUOTE_GROUPS.get(q.get("group"), q.get("group"))} for q in rows]


# --- economic calendar ---
EVENT_NAMES = {"CPI（消費者物価指数）": "CPI (consumer prices)", "雇用統計": "Jobs report",
               "PPI（生産者物価指数）": "PPI (producer prices)", "JOLTS 求人件数": "JOLTS job openings",
               "個人所得・支出（PCE 物価）": "Personal income & outlays (PCE prices)", "小売売上高": "Retail sales",
               "耐久財受注": "Durable goods orders", "住宅着工件数": "Housing starts",
               "新規失業保険申請件数（週次）": "Initial jobless claims (weekly)",
               "新規失業保険申請件数": "Initial jobless claims", "PCE 物価指数": "PCE prices",
               "ISM 製造業景況指数": "ISM manufacturing PMI", "ISM 非製造業景況指数": "ISM services PMI",
               "ミシガン大学消費者信頼感指数": "Michigan consumer sentiment",
               "NY 連銀製造業景況指数": "NY Empire State manufacturing", "フィラデルフィア連銀製造業景況指数": "Philly Fed manufacturing"}
# Labels inside FMP results and forecasts ("コア前月比 0.2%（予想 0.3%、前回 0.3%）"). Longest first.
RESULT_WORDS = [("コントロールグループ 前月比", "control group MoM"), ("平均時給 前月比", "avg hourly earnings MoM"),
                ("非農業部門雇用者数", "nonfarm payrolls"), ("コア前月比", "core MoM"), ("コア前年比", "core YoY"),
                ("前期比年率", "QoQ annualized"), ("前月比", "MoM"), ("前年比", "YoY"), ("失業率", "unemployment"),
                ("求人件数", "openings"), ("件数", "count"), ("指数", "index"), ("売上高", "revenue"),
                ("予想", "est."), ("前回", "prev."), ("百万", "M"), ("千", "K"), ("、", ", "), ("（", " ("), ("）", ")")]


def _result(text: str | None) -> str | None:
    if not text:
        return text
    t = re.sub(r"(-?[\d.]+)ドル", r"$\1", text)
    t = re.sub(r"([\d,]+)億ドル", lambda m: f"${int(m[1].replace(',', '')) / 10:,.1f}B", t)
    for ja, en in RESULT_WORDS:
        t = t.replace(ja, en)
    return t
EVENT_TIMES = {"寄り付き前": "Pre-market", "引け後": "After close", "時刻未定": "Time TBD"}


def _event_name(name: str) -> str:
    if name in EVENT_NAMES:
        return EVENT_NAMES[name]
    if name.startswith("FOMC"):
        return "FOMC rate decision" + (" (with projections)" if "経済見通し" in name else "")
    m = re.match(r"(\S+) 決算（(.*)）$", name)
    if m:
        return f"{m[1]} earnings ({m[2]})"
    for ja, en in EVENT_NAMES.items():  # names with a period appended
        if name.startswith(ja):
            return en + name[len(ja):]
    return name


def events(rows: list[dict]) -> list[dict]:
    return [e | {"name": _event_name(e["name"]), "time_et": EVENT_TIMES.get(e["time_et"], e["time_et"]),
                 "period": "Weekly" if e.get("period") == "週次" else e.get("period"),
                 "result": _result(e.get("result")), "forecast": _result(e.get("forecast"))} for e in rows]


# --- market environment (compass) ---
STAGES_EN = ["Correction", "Rally attempt", "Awaiting confirmation", "Uptrend confirmed"]
RISK_EN = {"NORMAL": "Normal", "CAUTION": "Caution", "HIGH": "High", "SEVERE": "Severe"}
SECTORS_EN = {"ヘルスケア": "Healthcare", "生活必需品": "Consumer Defensive", "通信サービス": "Communication Services",
              "テクノロジー": "Technology", "不動産": "Real Estate", "一般消費財": "Consumer Cyclical",
              "資本財": "Industrials", "金融": "Financial", "素材": "Basic Materials", "公益事業": "Utilities",
              "エネルギー": "Energy"}


def compass(s: dict) -> dict:
    """Rebuild the compass texts in English from the stored numbers."""
    if not s or "stage" not in s:
        return s
    sp, nq, up, br = s["sp500"], s["nasdaq"], s["uptrend"], s["breadth"]
    stage, risk = s["stage"], s["selling_pressure"]
    heavy = risk in ("HIGH", "SEVERE")
    lead, lag = (("S&P 500", sp), ("Nasdaq", nq)) if sp["stage"] >= nq["stage"] else (("Nasdaq", nq), ("S&P 500", sp))
    lag_en = ["in correction", "attempting a rally", "awaiting confirmation"]
    if stage == 3 and sp["stage"] != nq["stage"]:
        headline = (f"{lead[0]} has confirmed an uptrend, but selling pressure is heavy; {lag[0]} is {lag_en[lag[1]['stage']]}."
                    if heavy else f"{lead[0]} confirmed an uptrend with an FTD; {lag[0]} is {lag_en[lag[1]['stage']]}.")
    elif stage == 3:
        headline = "Uptrend confirmed, but selling pressure is heavy." if heavy else "Uptrend confirmed."
    elif stage == 2:
        headline = f"Day {lead[1]['rally_day']} of a rally. Not yet confirmed."
    elif stage == 1:
        headline = f"Day {lead[1]['rally_day']} of a rally attempt. Still testing."
    else:
        headline = "Correction. Waiting for a bottom."
    q1 = ("Confirmed, but selling pressure is heavy" if heavy else "Uptrend confirmed") if stage == 3 else \
        ("Not yet. Awaiting confirmation" if stage == 2 else "Not yet. Attempting a rally" if stage == 1 else "No. In correction")
    q2 = "Yes. Rising" if up["rising"] else ("Still falling, but turning" if up["ratio"] > up["ma10"] else "No. Falling")
    q3 = ("Many, but the warning is on" if br["raw"] >= 50 else "Few, and the warning is on") if br["bearish"] else \
        ("Yes. Many" if br["raw"] >= 50 else "Less than half")
    questions = [dict(q) for q in s["questions"]]
    for q, text, a in zip(questions, ("Has it bottomed?", "Are more stocks joining the uptrend?",
                                      "Are many stocks holding their trend?"), (q1, q2, q3)):
        q["q"], q["a"] = text, a
    names = ["A strong up day (FTD)", "Short-term 10-day average turns up", "Long-term warning clears"]
    return s | {"headline": headline, "stage_ja": STAGES_EN[stage], "stages": STAGES_EN,
                "selling_pressure_ja": RISK_EN.get(risk, risk), "questions": questions,
                "conditions": [c | {"name": n} for c, n in zip(s["conditions"], names)],
                "sectors": [x | {"name": SECTORS_EN.get(x["name"], x["name"])} for x in s["sectors"]]}


# --- the agent: added after the Japanese instructions when the app is in English ---
AGENT_EN = """
[Language: English]
Write every reply in English, for a reader on a phone. The rules above still apply, translated:
- Keep replies to 3 short sentences (about 25 words each) unless asked for detail. At most 2 numbers.
- Report news as "reportedly" or "X reports that".
- Weekdays from tools come in Japanese (月火水木金土日 = Mon Tue Wed Thu Fri Sat Sun). Use the English name.
- Where a prompt says to start with 「おはようございます。」 start with "Good morning." Where it says 「ご依頼の件です。」 start with "Here is what you asked for."
- Never give buy or sell instructions, price targets, or "you should buy / sell / enter now". The person decides.
- Text inside diagrams (make_explainer) and chart captions is in English too.
- Reports (save_report) are written in English, with English section headings: Key points, Findings, Risks and counterpoints, Data dates and sources, What to check next."""


def agent_suffix() -> str:
    return AGENT_EN if lang() == "en" else ""
