"""Picture-led explainers the chat agent can show in a reply, in the spirit of "explain like I'm five":
one big sentence, a few panels with an icon and very few words, and one "so what" line.

The agent never writes HTML. It sends a small structured spec through the desk MCP tool; this module checks and
trims it, stores it in market.db, and the page draws it with its own fixed templates (text is escaped there).
"""
from __future__ import annotations

import json
import time

import market

SCHEMA = "CREATE TABLE IF NOT EXISTS explainers(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, spec TEXT)"
KINDS = {
    "steps": "a chain of causes or steps, top to bottom (2-6 panels)",
    "cycle": "a loop that comes back to the start (3-6 panels)",
    "compare": "two or three things side by side (2-3 panels)",
    "balance": "two sides pulling against each other, with which way it tips now (exactly 2 panels; tilt left/right/even)",
    "gauge": "where something sits on a scale (3-5 panels = zones from low to high; position 0-100 with a marker label)",
}
LIMITS = {"steps": (2, 6), "cycle": (3, 6), "compare": (2, 3), "balance": (2, 2), "gauge": (3, 5)}


def _txt(v, n: int) -> str:
    s = " ".join(str(v or "").split())
    latin = sum(not c.isascii() for c in s) <= len(s) // 10
    if latin:  # English needs two to three times the characters of Japanese for the same idea
        n = n * 5 // 2
    if len(s) <= n:
        return s
    cut = s[:n - 1]
    if " " in cut and latin:  # end on a whole word
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ,;:-") + "…"


def clean(kind: str, title: str, panels: list, so_what: str = "", tilt: str = "even",
          position: int = 50, marker: str = "") -> dict | str:
    """A checked spec, or the reason it was refused."""
    if kind not in KINDS:
        return "kind must be one of: " + ", ".join(KINDS)
    lo, hi = LIMITS[kind]
    if not isinstance(panels, list) or not lo <= len(panels) <= hi:
        return f"{kind} needs {lo} to {hi} panels."
    items = []
    for p in panels:
        if not isinstance(p, dict) or not _txt(p.get("label"), 16):
            return "Each panel needs a label."
        items.append({"icon": _txt(p.get("icon"), 4), "label": _txt(p.get("label"), 16),
                      "text": _txt(p.get("text"), 48)})
    spec = {"kind": kind, "title": _txt(title, 60), "panels": items, "so_what": _txt(so_what, 70)}
    if not spec["title"]:
        return "Give a title: the idea in one short sentence."
    if kind == "balance":
        spec["tilt"] = tilt if tilt in ("left", "right", "even") else "even"
    if kind == "gauge":
        try:
            spec["position"] = max(0, min(100, int(position)))
        except (TypeError, ValueError):
            return "position must be a number from 0 to 100."
        spec["marker"] = _txt(marker, 16)
    return spec


def save(spec: dict) -> int:
    with market.db() as c:
        c.execute(SCHEMA)
        return c.execute("INSERT INTO explainers(created, spec) VALUES(?,?)",
                         (time.time(), json.dumps(spec, ensure_ascii=False))).lastrowid


def load(eid: int) -> dict | None:
    with market.db() as c:
        c.execute(SCHEMA)
        row = c.execute("SELECT spec FROM explainers WHERE id=?", (eid,)).fetchone()
    return json.loads(row[0]) if row else None


def texts(spec: dict) -> str:
    """All words in a spec, for the forbidden-phrase check."""
    parts = [spec.get("title", ""), spec.get("so_what", ""), spec.get("marker", "")]
    for p in spec.get("panels", []):
        parts += [p.get("label", ""), p.get("text", "")]
    return "\n".join(parts)
