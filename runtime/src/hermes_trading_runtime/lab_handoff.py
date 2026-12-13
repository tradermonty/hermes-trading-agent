"""TraderMonty Lab experiment handoff for Coach: `hermes-trading review lab-check` (Practice 09, issue #34).

A Lab experiment is a simulation. Its handoff carries three groups:
experiment conditions, summary results and the user's question. This module
checks one handoff file against a versioned schema and previews it locally.

It reads one file and writes nothing: no state dir, no decision records, no
broker records, no upload and no community posting. Free text (titles,
descriptions, the question) is shown as quoted data and never interpreted.
It does not detect or remove personal information; the preview asks the user
to read the original text themselves.

Units are fixed by the schema so a number cannot be read two ways:
returns are annualized percentages, drawdowns are positive magnitudes in
percent (28.9 means a 28.9% peak-to-trough fall), costs are basis points per
side. Differences are strategy minus benchmark, in percentage points.

The existing `review handoffs` files (CTS coach, replay, rule experiment)
serve a different flow: they export real decision records.
"""
from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema

FORMAT = "tradermonty-lab-handoff/v1"
SCHEMA_ID = "https://github.com/tradermonty/hermes-trading-agent/schemas/lab-experiment-handoff.v1.schema.json"
MAX_TEXT = 4000

_TEXT = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}
_PCT = {"type": "number", "minimum": -100, "maximum": 10000}
_MAGNITUDE = {"type": "number", "minimum": 0, "maximum": 100}
_DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": props, "required": required}


_SIDE = _obj({"annualized_return_pct": _PCT, "max_drawdown_pct": _MAGNITUDE}, ["annualized_return_pct",
                                                                               "max_drawdown_pct"])

SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": SCHEMA_ID,
    "title": "TraderMonty Lab experiment handoff (simulation) v1",
    **_obj({
        "format": {"const": FORMAT},
        "language": {"enum": ["en", "ja"]},
        "experiment": _obj({
            "title": _TEXT,
            "description": _TEXT,
            "inputs": {"enum": ["sample", "real"],
                       "description": "sample: bundled or synthetic data; real: market history the user supplied"},
            "period": _obj({"start": _DATE, "end": _DATE}, ["start", "end"]),
            "costs": _obj({"commission_bps_per_side": {"type": "number", "minimum": 0, "maximum": 1000},
                           "slippage_bps_per_side": {"type": "number", "minimum": 0, "maximum": 1000}},
                          ["commission_bps_per_side", "slippage_bps_per_side"]),
            "benchmark": _obj({"symbol": {"type": "string", "pattern": r"^[A-Z][A-Z0-9.\-]{0,9}$"},
                               "return_basis": {"enum": ["total_return", "price_return"]}},
                              ["symbol", "return_basis"]),
        }, ["title", "inputs", "period", "costs", "benchmark"]),
        "results": _obj({
            "units": _obj({"return": {"const": "annualized_percent"},
                           "drawdown": {"const": "positive_magnitude_percent"}}, ["return", "drawdown"]),
            "strategy": _SIDE,
            "benchmark": _SIDE,
            "trade_count": {"type": "integer", "minimum": 0},
        }, ["units", "strategy", "benchmark"]),
        "question": _TEXT,
    }, ["format", "language", "experiment", "results", "question"]),
}

# Keys that would carry account or broker data; refused anywhere with a clear message.
_ACCOUNT_KEYS = re.compile(r"(account|acct|broker|api[_-]?key|secret|token|password|routing|iban|ssn|"
                           r"portfolio_id|order_id|position)", re.I)


class LabHandoffError(ValueError):
    """The handoff does not match the schema; carries every problem found."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _account_keys(data: Any, path: str = "") -> list[str]:
    found = []
    if isinstance(data, dict):
        for key, value in data.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and _ACCOUNT_KEYS.search(key):
                found.append(f"{where}: account or broker fields are not allowed in a Lab handoff")
            found += _account_keys(value, where)
    elif isinstance(data, list):
        for n, value in enumerate(data):
            found += _account_keys(value, f"{path}[{n}]")
    return found


def _period(data: dict) -> list[str]:
    try:
        period = data["experiment"]["period"]
        start, end = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    except (KeyError, TypeError):
        return []
    except ValueError:
        return ["experiment.period: start and end must be real calendar dates"]
    if end <= start:
        return [f"experiment.period: end {end} must be after start {start}"]
    return []


def validate(data: Any) -> dict:
    """Return the handoff when valid, else raise LabHandoffError with every problem."""
    problems = _account_keys(data)
    validator = jsonschema.Draft202012Validator(SCHEMA)
    for err in sorted(validator.iter_errors(data), key=lambda e: list(map(str, e.absolute_path))):
        where = ".".join(map(str, err.absolute_path)) or "(top level)"
        message = err.message
        if err.validator == "minimum" and where.endswith("max_drawdown_pct"):
            message = (f"{err.instance} is negative: drawdowns are positive magnitudes (28.9 means a 28.9% fall); "
                       "a reversed sign convention is refused")
        elif err.validator == "const" and where.startswith("results.units"):
            message = f"{err.instance!r} is ambiguous here; use {err.validator_value!r}"
        elif err.validator == "additionalProperties":
            message = f"unknown key(s): {message.split('(')[-1].rstrip(')')}"
        problems.append(f"{where}: {message}")
    if isinstance(data, dict):
        problems += _period(data)
    if problems:
        raise LabHandoffError(sorted(set(problems)))
    return data


def load(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise LabHandoffError([f"{Path(path).name}: not readable JSON ({exc.__class__.__name__})"]) from exc
    return validate(data)


def _pp(a: float, b: float) -> str:
    diff = Decimal(str(a)) - Decimal(str(b))
    return f"{diff:+.1f}" if diff == diff.quantize(Decimal("0.1")) else f"{diff:+}"


def preview(data: dict, source: str) -> dict:
    s, b = data["results"]["strategy"], data["results"]["benchmark"]
    exp = data["experiment"]
    return {
        "format": "hermes-lab-check/v1",
        "source_file": source,
        "handoff_format": data["format"],
        "output_type": "simulation_preview",
        "language": data["language"],
        "experiment": exp,
        "comparison": {
            "basis": "strategy minus benchmark, percentage points",
            "annualized_return_pp": _pp(s["annualized_return_pct"], b["annualized_return_pct"]),
            "max_drawdown_pp": _pp(s["max_drawdown_pct"], b["max_drawdown_pct"]),
            "drawdown_note": "drawdowns are positive magnitudes: a negative difference means a shallower fall",
        },
        "results": data["results"],
        "question": data["question"],
        "boundaries": [
            "This is a simulation, not a trading decision; decision counts and broker records are not changed.",
            "Nothing is uploaded or posted; this preview stays on this machine.",
            "Free text is shown as data. This check does not find or remove personal information: read the "
            "original text yourself before sharing it.",
        ],
    }


def _quoted(text: str) -> str:
    return "\n".join("> " + line.replace("`", "'") for line in text.splitlines() or [""])


def render(view: dict) -> str:
    exp, cmp_, res = view["experiment"], view["comparison"], view["results"]
    lines = [
        f"# Lab handoff preview (simulation): {view['source_file']}",
        "",
        f"- Format {view['handoff_format']}; language {view['language']}; inputs {exp['inputs']}",
        f"- Period {exp['period']['start']} to {exp['period']['end']}; costs {exp['costs']['commission_bps_per_side']} "
        f"bps commission and {exp['costs']['slippage_bps_per_side']} bps slippage per side",
        f"- Benchmark {exp['benchmark']['symbol']} ({exp['benchmark']['return_basis']})",
        "",
        "## Results (annualized return %, max drawdown as a positive %)",
        f"- Strategy: return {res['strategy']['annualized_return_pct']}%, drawdown {res['strategy']['max_drawdown_pct']}%",
        f"- Benchmark: return {res['benchmark']['annualized_return_pct']}%, drawdown "
        f"{res['benchmark']['max_drawdown_pct']}%",
        f"- Difference ({cmp_['basis']}): return {cmp_['annualized_return_pp']} pp, drawdown "
        f"{cmp_['max_drawdown_pp']} pp ({cmp_['drawdown_note']})",
    ]
    if "trade_count" in res:
        lines.append(f"- Simulated trades: {res['trade_count']}")
    lines += ["", "## Experiment title (as written)", _quoted(exp["title"])]
    if exp.get("description"):
        lines += ["", "## Description (as written)", _quoted(exp["description"])]
    lines += ["", "## Your question (as written)", _quoted(view["question"]), "", "## Boundaries"]
    lines += [f"- {b}" for b in view["boundaries"]]
    return "\n".join(lines) + "\n"
