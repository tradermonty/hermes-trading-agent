"""Offline first-week walkthrough: `hermes-trading example week` (Practice 10, issue #35).

Runs the public CLI over one synthetic week (Mon 2026-12-07 to Fri
2026-12-11) in an isolated working directory. It needs no API key, network,
model or brokerage account, and never touches the normal state directory:
while it runs, the state dir, runtime config and HOME point inside the
working directory, and the environment is restored afterwards.

The week shows: morning preparation (market session from a bundled
synthetic calendar), journaling an enter and a pass, a concentration flag
with its evidence, a quiet long-term portfolio, the weekly review in trade,
investment and both modes, goals that keep long-term and swing apart, and a
question carried to next week. Every step is a real CLI command; the steps
and their key results are returned so CI can compare them with the expected
outcome (``EXPECTED``).

Running it again in the same working directory adds no records, links or
questions: each record and link is noted in the week's manifest as soon as it
is written, and follow-up import is idempotent. A working directory must be
empty or one this command made (it holds the manifest), and it may not be or
contain the normal state directory, so user files are never overwritten.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import tempfile
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import yaml

SYNTHETIC_LABEL = "SYNTHETIC EXAMPLE WEEK - fictional records and holdings, not market data"
WEEK = ("2026-12-07", "2026-12-11")
AS_OF = "2026-12-12T10:00:00-05:00"
BY = "Example Operator"
MANIFEST = "example-week.json"
# Variables the CLI reads; all are replaced while the example runs.
ISOLATED_ENV = ("HERMES_TRADING_STATE_DIR", "HERMES_TRADING_CONFIG", "HERMES_TRADING_PROFILE_ROOT", "HOME",
                "HERMES_HOME", "HERMES_TRADING_BIN", "ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY",
                "APCA_API_KEY_ID", "APCA_API_SECRET_KEY")

RECORDS = {
    "swing-enter": {"ticker": "SYN-A", "setup": "breakout", "decision_date": "2026-12-08", "decision": "enter",
                    "evaluability": "assessable", "rationale": "Synthetic: tight base, volume dry-up, pivot clear.",
                    "outcome": {"status": "open"}},
    "swing-pass": {"ticker": "SYN-C", "setup": "pullback", "decision_date": "2026-12-09", "decision": "pass",
                   "evaluability": "assessable", "rationale": "Synthetic: pullback into the 21-day average.",
                   "skip_reason": "Earnings in two days; the plan skips entries before earnings."},
    "core-add": {"ticker": "SYN-A", "setup": "long-term add", "decision_date": "2026-12-10", "decision": "enter",
                 "evaluability": "not_assessable", "rationale": "Synthetic: monthly contribution to the core holding.",
                 "outcome": {"status": "open"}},
}
GOAL_OF = {"swing-enter": "swing", "swing-pass": "swing", "core-add": "core"}
GOALS = {"goals": [
    {"goal_id": "core", "name": "Long-term core", "kind": "long_term", "cadence": "monthly",
     "objective": "Synthetic: hold a few quality compounders for years."},
    {"goal_id": "swing", "name": "Swing trades", "kind": "swing", "cadence": "weekly",
     "objective": "Synthetic: small, rule-based trades of days to weeks."},
]}
SNAPSHOT = {
    "as_of": "2026-12-11T16:05:00-05:00", "source": "synthetic example week",
    "account": {"id": "SYN-ACCT-0001", "currency": "USD", "equity": 100000, "cash": 40000},
    "positions": [{"symbol": "SYN-A", "qty": 100, "market_value": 35000},
                  {"symbol": "SYN-B", "qty": 50, "market_value": 25000}],
}
PORTFOLIO = {
    "as_of": "2026-12-11T16:30:00-05:00", "goal_id": "core", "source": "synthetic example week", "cash": 5000,
    "start_value": 99000, "tolerance_pct": 5,
    "holdings": [
        {"symbol": "SYN-A", "market_value": 57000, "target_weight_pct": 55, "tolerance_pct": 5,
         "rationale": "Synthetic compounder.", "invalidation": "Two years of falling returns on capital."},
        {"symbol": "SYN-D", "market_value": 38000, "target_weight_pct": 40, "tolerance_pct": 5,
         "rationale": "Synthetic dividend grower.", "invalidation": "Dividend cut."},
    ],
    "contributions": [{"scheduled_on": "2026-12-10", "amount": 1000, "symbol": "SYN-A"}],
    "transactions": [{"date": "2026-12-10", "type": "contribution", "symbol": "SYN-A", "amount": 1000}],
    "transactions_cover": {"from": "2026-12-07", "to": "2026-12-11"},
    "dividends": [],
    "dividends_cover": {"from": "2026-12-07", "to": "2026-12-11"},
    "thesis_reviews": [{"symbol": "SYN-A", "date": "2026-12-11", "status": "intact"},
                       {"symbol": "SYN-D", "date": "2026-12-11", "status": "intact"}],
}


def _calendar() -> dict:
    """A small synthetic NYSE-shaped calendar around the example week (weekdays, Christmas closed)."""
    sessions, day = [], date(2026, 11, 30)
    while day <= date(2026, 12, 31):
        if day.weekday() < 5 and day != date(2026, 12, 25):
            close = "13:00" if day == date(2026, 12, 24) else "16:00"
            sessions.append({"date": day.isoformat(), "open": "09:30", "close": close})
        day += timedelta(days=1)
    return {"source": "synthetic-example-week", "market_timezone": "America/New_York",
            "coverage": {"start": "2026-11-30", "end": "2026-12-31"}, "sessions": sessions}


@contextlib.contextmanager
def _isolated(work: Path) -> Iterator[dict[str, str]]:
    saved = {k: os.environ.get(k) for k in ISOLATED_ENV}
    env = {"HERMES_TRADING_STATE_DIR": str(work / "state"), "HERMES_TRADING_CONFIG": str(work / "runtime.yaml"),
           "HOME": str(work / "home")}
    try:
        for key in ISOLATED_ENV:
            os.environ.pop(key, None)
        os.environ.update(env)
        yield env
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _write_inputs(work: Path) -> dict[str, Path]:
    (work / "home").mkdir(parents=True, exist_ok=True)
    (work / "inputs").mkdir(exist_ok=True)
    files = {"calendar": work / "inputs" / "calendar.yaml", "snapshot": work / "inputs" / "snapshot.json",
             "portfolio": work / "inputs" / "portfolio-core.yaml"}
    files["calendar"].write_text(yaml.safe_dump(_calendar(), sort_keys=False))
    files["snapshot"].write_text(json.dumps(SNAPSHOT, indent=2))
    files["portfolio"].write_text(yaml.safe_dump(PORTFOLIO, sort_keys=False))
    (work / "runtime.yaml").write_text(yaml.safe_dump({
        "broker": {"provider": "alpaca", "environment": "paper", "access": "read"},
        "market": {"calendar": {"provider": "fixture", "fixture": str(files["calendar"])}}}))
    for name, record in RECORDS.items():
        path = work / "inputs" / f"record-{name}.yaml"
        path.write_text(yaml.safe_dump(record, sort_keys=False))
        files[f"record-{name}"] = path
    return files


class ExampleError(ValueError):
    """The working directory cannot be used (usage error)."""


def _check_workdir(work: Path) -> dict:
    """Refuse a directory that is not empty and not ours, or that holds the normal state dir."""
    from .paths import resolve_paths

    try:
        normal = resolve_paths(dict(os.environ)).state_dir.resolve()
    except Exception:  # noqa: BLE001 - an unset or invalid setting cannot overlap
        normal = None
    if normal is not None and (work == normal or normal.is_relative_to(work) or work.is_relative_to(normal)):
        raise ExampleError(f"--workdir {work} overlaps the normal state directory {normal}; choose another folder")
    manifest_path = work / MANIFEST
    if work.exists() and any(work.iterdir()) and not manifest_path.is_file():
        raise ExampleError(f"--workdir {work} is not empty and was not made by `example week`; "
                           "use an empty or new folder")
    if not manifest_path.is_file():
        return {"records": {}, "links": []}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest.get("records"), dict) or not isinstance(manifest.get("links"), list):
            raise ValueError("unexpected shape")
    except (OSError, ValueError, AttributeError) as exc:
        raise ExampleError(f"{manifest_path} is damaged ({exc}); use a new folder") from exc
    return manifest


def _run(argv: list[str]) -> tuple[int, str, str]:
    from .cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:  # argparse errors
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


def run_week(work: Path) -> dict:
    """Run the week in `work` (created if missing). Returns the steps and their key results."""
    work = Path(work).expanduser().resolve()
    manifest = _check_workdir(work)
    work.mkdir(parents=True, exist_ok=True)
    manifest_path = work / MANIFEST

    def save_manifest() -> None:
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))

    save_manifest()
    steps: list[dict] = []
    with _isolated(work):
        files = _write_inputs(work)

        def step(title: str, argv: list[str], key=None) -> dict:  # noqa: ANN001
            code, out, err = _run(argv)
            data = None
            if "--json" in argv and code in (0, 1) and out.strip().startswith(("{", "[")):
                data = json.loads(out)
            ok = code == 0 and (data is not None or "--json" not in argv)
            entry = {"title": title, "command": "hermes-trading " + " ".join(shlex.quote(_short(a, work, manifest))
                                                                             for a in argv),
                     "exit": code, "result": key(data, out) if key and ok else None}
            if code != 0:
                entry["error"] = err.strip().splitlines()[-1:] or ["(no message)"]
            steps.append(entry)
            return {"code": code, "out": out, "data": data}

        step("Mon 06:00 PT, morning preparation: which session is this brief for?",
             ["market", "session", "--at", "2026-12-07T06:00:00-08:00", "--json"],
             lambda d, _: {"status": d["session"]["status"], "phase": d["session"]["phase"],
                           "last_completed_session": d["session"]["last_completed"]["date"]})
        step("Set up the state directory", ["state", "init"], lambda _d, _o: "ok")
        goals_dir = work / "state" / "goals"
        goals_dir.mkdir(mode=0o700, exist_ok=True)
        (goals_dir / "goals.yaml").write_text(yaml.safe_dump(GOALS, sort_keys=False))
        records_dir = work / "state" / "reviews" / "records"
        for name in RECORDS:
            if name in manifest["records"] and (records_dir / f"{manifest['records'][name]}.json").is_file():
                steps.append({"title": f"Journal {name} (already saved in an earlier run)", "command": "-",
                              "exit": 0, "result": "skipped: already saved"})
                continue
            res = step(f"Journal {name}: {RECORDS[name]['ticker']} {RECORDS[name]['decision']}",
                       ["review", "record", "--file", str(files[f"record-{name}"]), "--json"],
                       lambda d, _: {"decision": RECORDS[name]["decision"]})
            if res["code"] == 0 and res["data"]:
                manifest["records"][name] = res["data"]["record_id"]
                save_manifest()  # at once, so an interrupted run never journals the same record twice
        for name, goal in GOAL_OF.items():
            rid = manifest["records"].get(name)
            if rid and rid not in manifest["links"]:
                res = step(f"Classify {name} under goal {goal}", ["goal", "link", rid, goal, "--by", BY, "--json"],
                           lambda d, _: {"goal": d["goal_id"]})
                if res["code"] == 0:
                    manifest["links"].append(rid)
                    save_manifest()
        step("Goals: same ticker, two purposes", ["goal", "list", "--json"],
             lambda d, _: d["current_records"])
        step("Fri after close: concentration check (cap 30% of equity)",
             ["portfolio", "check", "--snapshot", str(files["snapshot"]), "--cap-pct", "30",
              "--as-of", "2026-12-11T16:30:00-05:00", "--json"],
             lambda d, _: {"status": d["status"], "flagged": d["above_cap"],
                           "evidence": [f"{r['symbol']} {r['weight_pct']}% of equity vs cap 30%"
                                        for r in d["positions"] if r["check"] == "above_cap"]})
        weekly = ["review", "weekly", "--from", WEEK[0], "--to", WEEK[1], "--as-of", AS_OF]
        trade = step("Weekly review, trade mode (swing goal)", [*weekly, "--goal", "swing", "--json"],
                     lambda d, _: {"decisions": d["decisions"]["counts"],
                                   "questions": [q["id"] for q in d["follow_up_questions"]]})
        step("Weekly review, investment mode (core goal)",
             [*weekly, "--mode", "investment", "--portfolio", str(files["portfolio"]), "--goal", "core", "--json"],
             lambda d, _: {"status": d["investment"]["status"]})
        step("Weekly review, both modes in one report",
             [*weekly, "--mode", "both", "--portfolio", str(files["portfolio"]), "--json"],
             lambda d, _: {"trade_decisions": d["summary"]["trade"]["decisions"],
                           "investment": d["summary"]["investment"]["status"]})
        report = work / "weekly-trade.json"
        if trade["code"] in (0, 1):
            report.write_text(trade["out"])
        step("Carry this week's questions to next week",
             ["review", "followup", "import", str(report), "--by", BY, "--json"],
             lambda d, _: {"opened": len(d["opened"]), "already_open": len(d["already_open"])})
        step("Next Friday: questions due", ["review", "followup", "list", "--on", "2026-12-18", "--json"],
             lambda d, _: [q["question_id"] for q in d["due"]])
    return {"label": SYNTHETIC_LABEL, "workdir": str(work), "week": {"from": WEEK[0], "to": WEEK[1]},
            "steps": steps, "ok": all(s["exit"] == 0 for s in steps),
            "boundaries": ["No API key, network, model or brokerage account is used.",
                           "Only the working directory is written; the normal state directory is not touched.",
                           "The records and holdings are fictional; nothing here is a trade recommendation."]}


def _short(arg: str, work: Path, manifest: dict) -> str:
    """Display form: the working directory and record ids (which differ per run) as placeholders."""
    for name, rid in manifest["records"].items():
        arg = arg.replace(rid, f"<record:{name}>")
    return arg.replace(str(work), "<workdir>")


def summary(result: dict) -> list[dict]:
    """The comparable part of a run (no paths or ids), for CI."""
    return [{"title": s["title"], "exit": s["exit"], "result": s["result"]} for s in result["steps"]]


def run_in_temp(keep: Path | None = None) -> dict:
    """Run in `keep`, or in a temporary directory removed afterwards."""
    if keep is not None:
        return run_week(keep)
    with tempfile.TemporaryDirectory(prefix="hermes-example-week-") as tmp:
        result = run_week(Path(tmp))
        result["workdir"] = "(temporary, removed)"
        return result


def render(result: dict) -> str:
    lines = [f"# {result['label']}", f"Week {result['week']['from']} to {result['week']['to']}; "
             f"working directory {result['workdir']}", ""]
    for n, s in enumerate(result["steps"], start=1):
        lines.append(f"{n}. {s['title']}")
        lines.append(f"   $ {s['command']}")
        lines.append(f"   exit {s['exit']}: {json.dumps(s['result'], ensure_ascii=False)}"
                     + (f" ({s['error'][0]})" if s.get("error") else ""))
    lines += ["", *[f"- {b}" for b in result["boundaries"]]]
    return "\n".join(lines) + "\n"
