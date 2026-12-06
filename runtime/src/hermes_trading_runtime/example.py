"""Synthetic, key-free example: a journal summary over fictional closed trades.

Test-only data. The tickers are invented (SYN-*), no market data is read, and
the output is journal statistics, not a trade recommendation. It exists to
prove an install works end to end without API keys.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

SYNTHETIC_LABEL = "SYNTHETIC EXAMPLE - fictional trades, not market data"

# (ticker, setup, entry, exit, risk per share)
_TRADES = (
    ("SYN-A", "breakout", 50.00, 54.00, 2.00),
    ("SYN-B", "pullback", 20.00, 19.00, 1.00),
    ("SYN-C", "breakout", 80.00, 86.00, 3.00),
    ("SYN-D", "earnings drift", 35.00, 34.30, 0.70),
    ("SYN-E", "pullback", 12.00, 12.90, 0.60),
)


def run_example() -> dict:
    r_multiples = [round((exit_ - entry) / risk, 2) for _, _, entry, exit_, risk in _TRADES]
    wins = [r for r in r_multiples if r > 0]
    by_setup: dict[str, list[float]] = {}
    for (_, setup, *_rest), r in zip(_TRADES, r_multiples):
        by_setup.setdefault(setup, []).append(r)
    return {
        "label": SYNTHETIC_LABEL,
        "output_type": "journal",
        "data_freshness": "static fixture bundled with the runtime; no live data",
        "tickers": [t[0] for t in _TRADES],
        "trades": len(_TRADES),
        "win_rate": round(len(wins) / len(_TRADES), 2),
        "average_r": round(sum(r_multiples) / len(r_multiples), 2),
        "r_by_setup": {k: round(sum(v) / len(v), 2) for k, v in sorted(by_setup.items())},
        "next_human_action": (
            "Review your own journal the same way; connect claude-trading-skills "
            "(CLAUDE_TRADING_SKILLS_REPO) for trade-performance-coach."
        ),
    }


def save_example(result: dict, examples_dir: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = examples_dir / f"synthetic-review-{stamp}.json"
    with path.open("x", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2)
        fh.write("\n")
    return path


def render_text(result: dict) -> str:
    lines = [
        result["label"],
        f"Output type: {result['output_type']}",
        f"Data freshness: {result['data_freshness']}",
        f"Trades: {result['trades']}  Win rate: {result['win_rate']:.0%}  Average R: {result['average_r']}",
        "R by setup: " + ", ".join(f"{k} {v}" for k, v in result["r_by_setup"].items()),
        f"Next human action: {result['next_human_action']}",
    ]
    if result.get("saved_to"):
        lines.append(f"Saved to: {result['saved_to']}")
    return "\n".join(lines)
