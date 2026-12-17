"""The library: research reports the chat wrote, skill run reports, explainers and charts, to browse and download.

Reports are saved by the chat agent's save_report tool as Markdown in market.db. Skill runs are read from
~/.trading-app/skill-runs, explainers from market.db, charts from the [[chart ...]] lines in the chat.
Downloads are the Markdown itself or a PDF made here with ReportLab's built-in Japanese font (no font files).
"""
from __future__ import annotations

import io
import json
import re
import time
from contextlib import contextmanager
from pathlib import Path

import market

RUN = market.RUN
RUNS = RUN / "skill-runs"
SCHEMA = "CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, title TEXT, body TEXT)"
TITLE_MAX, BODY_MAX = 80, 40000
RUN_ID = re.compile(r"^\d{8}-\d{6}-(?:[0-9a-f]{4}-)?([a-z0-9-]+)$")
CHART = re.compile(r"\[\[chart ([\^A-Z0-9.,=-]{1,60}) (\d{4}-\d{2}-\d{2}) (\d{4}-\d{2}-\d{2})\]\]")


@contextmanager
def _db():
    with market.db() as c:
        c.execute(SCHEMA)
        yield c


def save_report(title: str, body: str) -> int | str:
    title = " ".join(str(title or "").split())[:TITLE_MAX]
    body = str(body or "").strip()
    if not title or len(body) < 200:
        return "Give a title and the full report in Markdown (at least a few paragraphs)."
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX] + "\n\n…(cut)"
    with _db() as c:
        return c.execute("INSERT INTO reports(created, title, body) VALUES(?,?,?)", (time.time(), title, body)).lastrowid


def report(rid: int) -> dict | None:
    with _db() as c:
        row = c.execute("SELECT id, created, title, body FROM reports WHERE id=?", (rid,)).fetchone()
    return dict(zip(("id", "created", "title", "body"), row)) if row else None


def _run_report(run: str) -> Path | None:
    if not RUN_ID.match(run or "") or not (RUNS / run / ".exit").exists():
        return None  # unknown, or still running
    files = sorted((RUNS / run).rglob("*.md"), key=lambda f: f.stat().st_mtime, reverse=True)
    return files[0] if files else None


def run_doc(run: str) -> dict | None:
    f = _run_report(run)
    if not f:
        return None
    skill = RUN_ID.match(run).group(1)
    created = time.mktime(time.strptime(run[:15], "%Y%m%d-%H%M%S"))
    import skillrun
    return {"id": run, "created": created, "title": f"{skill} {time.strftime('%Y-%m-%d %H:%M', time.localtime(created))}",
            "body": skillrun.scrub(f.read_text("utf-8", errors="replace"))[:BODY_MAX * 3]}


def items(messages: list[dict]) -> list[dict]:
    """Everything in the library, newest first."""
    out = []
    with _db() as c:
        for i, created, title in c.execute("SELECT id, created, title FROM reports"):
            out.append({"kind": "report", "id": i, "created": created, "title": title})
        c.execute("CREATE TABLE IF NOT EXISTS explainers(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, spec TEXT)")
        for i, created, spec in c.execute("SELECT id, created, spec FROM explainers"):
            out.append({"kind": "explainer", "id": i, "created": created, "title": json.loads(spec).get("title", "")})
    for d in sorted(RUNS.iterdir()) if RUNS.is_dir() else []:
        doc = _run_report(d.name)
        if doc:
            m = RUN_ID.match(d.name)
            out.append({"kind": "run", "id": d.name, "created": time.mktime(time.strptime(d.name[:15], "%Y%m%d-%H%M%S")),
                        "title": m.group(1)})
    seen = set()
    for msg in messages:
        if msg.get("role") != "agent":
            continue
        for m in CHART.finditer(msg.get("text", "")):
            key = f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
            if key not in seen:
                seen.add(key)
                out.append({"kind": "chart", "id": key, "created": msg.get("at", 0),
                            "title": f"{m.group(1).replace(',', ' / ')}  {m.group(2)} – {m.group(3)}"})
    return sorted(out, key=lambda x: x["created"], reverse=True)


def _gist(body: str) -> str:
    """The first real line of a report: usually its first key point."""
    for line in body.splitlines():
        if line.lstrip().startswith("#"):
            continue  # headings repeat the title
        line = re.sub(r"^\s*(?:[>*\-・•]+|\d+\.)\s*", "", line).replace("**", "").strip()
        if len(line) > 12 and not line.startswith("|") \
                and not re.match(r"(?i)(as[_ ]of|generated|date|data|source|出典|データ)\b\W", line):
            return line[:110]
    return ""


def catalog(query: str = "", n: int = 20) -> list[dict]:
    """Reports and skill results, newest first, each with a one-line gist. query matches title and body."""
    q = query.strip().lower()
    out = []
    with _db() as c:
        for i, created, title, body in c.execute("SELECT id, created, title, body FROM reports"):
            if not q or q in (title + body).lower():
                out.append({"kind": "report", "id": str(i), "created": created, "title": title, "gist": _gist(body)})
    for d in sorted(RUNS.iterdir()) if RUNS.is_dir() else []:
        f = _run_report(d.name)
        if not f:
            continue
        import skillrun
        body = skillrun.scrub(f.read_text("utf-8", errors="replace"))[:20000]
        skill = RUN_ID.match(d.name).group(1)
        if not q or q in (skill + body).lower():
            out.append({"kind": "run", "id": d.name, "created": time.mktime(time.strptime(d.name[:15], "%Y%m%d-%H%M%S")),
                        "title": skill, "gist": _gist(body)})
    out.sort(key=lambda x: x["created"], reverse=True)
    for x in out:
        x["date"] = time.strftime("%Y-%m-%d", time.localtime(x.pop("created")))
    return out[:n]


# --- PDF -----------------------------------------------------------------------------------------------------------

def _inline(s: str) -> str:
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s\"]+)\)", r'<link href="\2" color="#1f5fbf">\1</link>', s)


def _plain(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def pdf(title: str, body: str, created: float) -> bytes:
    try:
        return _pdf(title, body, created, _inline)
    except ValueError:  # markup ReportLab rejects, e.g. crossed bold and link: lay it out as plain text
        return _pdf(title, body, created, _plain)


def _pdf(title: str, body: str, created: float, _inline) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font = "HeiseiKakuGo-W5"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    base = ParagraphStyle("b", fontName=font, fontSize=10, leading=15, wordWrap="CJK")
    small = ParagraphStyle("s", parent=base, fontSize=8, leading=11, textColor=colors.HexColor("#666666"))
    heads = {1: ParagraphStyle("h1", parent=base, fontSize=16, leading=22, spaceBefore=6, spaceAfter=6),
             2: ParagraphStyle("h2", parent=base, fontSize=13, leading=18, spaceBefore=10, spaceAfter=4,
                               textColor=colors.HexColor("#1f3b66")),
             3: ParagraphStyle("h3", parent=base, fontSize=11, leading=16, spaceBefore=8, spaceAfter=2)}
    cell = ParagraphStyle("c", parent=base, fontSize=8, leading=11)
    story = [Paragraph(_inline(title), heads[1]),
             Paragraph(f"Monty Trading Research ・ {time.strftime('%Y-%m-%d %H:%M', time.localtime(created))}"
                       " ・ 調査の記録です。売買の推奨ではありません。", small), Spacer(1, 6)]
    bullets: list = []
    rows: list = []

    def flush():
        nonlocal bullets, rows
        if bullets:
            story.append(ListFlowable([ListItem(Paragraph(_inline(b), base), leftIndent=10) for b in bullets],
                                      bulletType="bullet", start="•", leftIndent=10))
            bullets = []
        if rows:
            width = max(len(r) for r in rows)
            data = [[Paragraph(_inline(c), cell) for c in r + [""] * (width - len(r))] for r in rows]
            t = Table(data, colWidths=[(A4[0] - 30 * mm) / width] * width, repeatRows=1)
            t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#bbbbbb")),
                                   ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f8")),
                                   ("VALIGN", (0, 0), (-1, -1), "TOP")]))
            story.extend([t, Spacer(1, 6)])
            rows = []

    for line in body.splitlines():
        m = re.match(r"^(#{1,3}) (.*)", line)
        if m:
            flush()
            if not (m.group(1) == "#" and m.group(2).strip() == title.strip()):
                story.append(Paragraph(_inline(m.group(2)), heads[min(len(m.group(1)) + 1, 3)]))
        elif re.match(r"^\s*[-*] ", line):
            if rows:
                flush()
            bullets.append(re.sub(r"^\s*[-*] ", "", line))
        elif line.startswith("|"):
            if bullets:
                flush()
            if not re.match(r"^\|[\s:|-]+\|$", line):
                rows.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif not line.strip():
            flush()
        else:
            flush()
            story.append(Paragraph(_inline(line), base))
    flush()
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm,
                      bottomMargin=15 * mm, title=title).build(story)
    return buf.getvalue()
