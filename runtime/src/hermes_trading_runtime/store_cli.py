"""`hermes-trading store ...`: the run / ticket / broker ID store (HERMES-05a).

Needs no keys and contacts no broker. ``ingest-capture`` reads a capture
directory written by ``hermes-trading alpaca capture``; the user running it
must be able to read that directory.

Exit codes: 0 done, 1 done but worth a look (capture not complete or not
attributable, fill gaps, conflicts, skipped rows), 2 refused or stopped (rerun it).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .store import LINK_KINDS, Store, StoreError


def _open() -> Store:
    from .cli import _safe_state_dir  # local import: cli imports this module

    return Store(_safe_state_dir())


def _out(data: dict, as_json: bool, text: str) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str) if as_json else text)


def _ref(value: str) -> tuple[str, str]:
    kind, sep, ident = value.partition(":")
    if not sep or kind not in LINK_KINDS or not ident:
        raise argparse.ArgumentTypeError(f"{value!r}: write KIND:ID with KIND one of {', '.join(LINK_KINDS)}")
    return kind, ident


def _cmd_ingest(args: argparse.Namespace) -> int:
    from .ingest import ingest_capture

    with _open() as store:
        report = ingest_capture(store, Path(args.capture_dir), run_id=args.run_id)
    data = report.to_dict()
    lines = [
        f"capture {report.capture_id}: {report.outcome} (stage {report.stage})",
        f"  capture status {report.capture_status}, complete {str(report.complete).lower()}, "
        f"attributable {str(report.attributable).lower()}",
        f"  originals {report.originals}, orders observed {report.orders_observed}, "
        f"fills new {report.fills_new}, already known {report.fills_known}, conflicts {report.fill_conflicts}",
    ]
    if report.from_stored_copies:
        lines.append("  read from the store's verified copies; the source directory was not used")
    if report.run_linked:
        lines.append(f"  linked to run {args.run_id}")
    if report.order_conflicts:
        lines.append(f"  order parent conflicts {report.order_conflicts}; see `store trace capture:{report.capture_id}`")
    if not report.attributable:
        lines.append("  account not attributable: originals kept, no orders or fills taken")
    for row in report.skipped_fill_rows:
        lines.append(f"  skipped fill row {row['id']} in {row['original']}: {row['reason']}")
    for gap in report.fill_gaps:
        lines.append(f"  fill gap {gap['order']} ({gap['symbol']}): order reports {gap['order_filled_qty']}, "
                     f"known fills {gap['known_fills_qty']}; not filled in")
    lines.append("No broker request was made; nothing was linked to a ticket automatically.")
    _out(data, args.json, "\n".join(lines))
    attention = (not report.complete or not report.attributable or report.fill_gaps
                 or report.fill_conflicts or report.order_conflicts or report.skipped_fill_rows)
    return 1 if attention else 0


def _cmd_ticket_add(args: argparse.Namespace) -> int:
    raw = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
    name = None if args.file == "-" else Path(args.file).name  # file name only, never the full path
    with _open() as store:
        result = store.add_ticket(raw, source_name=name)
    verb = "recorded" if result["created"] else "already recorded"
    _out(result, args.json, f"{result['ticket_id']} v{result['version']} ({result['research_status']}): {verb}")
    return 0


def _cmd_link(args: argparse.Namespace) -> int:
    if "record" in (args.a[0], args.b[0]):
        # `review link` checks the record is intact and current, and links only to an order, fill or ticket.
        raise StoreError("link a decision record with `hermes-trading review link`")
    with _open() as store:
        result = store.link(args.a, args.b, created_by=args.by, note=args.note)
    _out(result, args.json, f"{result['link_id']}: {'linked' if result['created'] else 'already linked'}")
    return 0


def _cmd_unlink(args: argparse.Namespace) -> int:
    with _open() as store:
        result = store.retract_link(args.link_id, retracted_by=args.by, note=args.note)
    _out(result, args.json, f"{result['link_id']}: {result['state']}")
    return 0


def _cmd_trace(args: argparse.Namespace) -> int:
    kind, ident = args.ref
    with _open() as store:
        data = store.trace(kind, ident)
    _out(data, True, "")
    bad = [o for o in data.get("originals", []) if o["check"] != "ok"]
    return 1 if bad else 0


def _cmd_unassigned(args: argparse.Namespace) -> int:
    with _open() as store:
        data = store.unassigned()
        data["fill_gaps"] = store.fill_gaps()
    if args.json:
        _out(data, True, "")
    else:
        lines = [f"orders without a ticket, thesis or strategy link: {len(data['orders'])}"]
        lines += [f"  {o['order']} {o['symbol']} {o['side']} {o['status']} client_order_id={o['client_order_id']}"
                  for o in data["orders"]]
        lines.append(f"fills without a link: {len(data['fills'])}")
        lines += [f"  {f['fill']} {f['symbol']} {f['side']} {f['qty']} @ {f['price']} {f['transaction_time']}"
                  for f in data["fills"]]
        lines.append(f"tickets without a broker order or fill link: {len(data['tickets_without_broker_link'])}")
        lines += [f"  {t['ticket_id']} {t['research_status']} {t['ticker']}" for t in data["tickets_without_broker_link"]]
        lines.append(f"orders whose filled_qty differs from known fills: {len(data['fill_gaps'])}")
        print("\n".join(lines))
    return 0


def _cmd_run_start(args: argparse.Namespace) -> int:
    with _open() as store:
        run_id = store.start_run(args.kind, run_id=args.run_id)
    _out({"run_id": run_id}, args.json, run_id)
    return 0


def _cmd_run_finish(args: argparse.Namespace) -> int:
    with _open() as store:
        row = store.finish_run(args.run_id, args.status, args.detail)
    _out(row, args.json, f"{row['run_id']}: {row['status']}")
    return 0


def _cmd_event(args: argparse.Namespace) -> int:
    raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise StoreError("event payload must be JSON") from None
    with _open() as store:
        result = store.record_event(args.key, args.kind, payload, run_id=args.run_id)
    _out(result, args.json, f"{args.key}: {'recorded' if result['created'] else 'already recorded'}")
    return 0


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("store", help="run, ticket and broker ID store (no keys, no broker requests)")
    s = p.add_subparsers(dest="store_command", required=True)

    q = s.add_parser("ingest-capture", help="ingest one Alpaca capture directory; safe to repeat")
    q.add_argument("capture_dir")
    q.add_argument("--run-id", help="attach the capture to a run started with `store run start`")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_ingest)

    q = s.add_parser("ticket", help="trade ticket versions")
    t = q.add_subparsers(dest="ticket_command", required=True)
    r = t.add_parser("add", help="record a saved trade ticket (YAML/JSON, or - for stdin)")
    r.add_argument("file")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_ticket_add)

    q = s.add_parser("link", help="record that two IDs belong together (operator decision)")
    q.add_argument("a", type=_ref, metavar="KIND:ID")
    q.add_argument("b", type=_ref, metavar="KIND:ID")
    q.add_argument("--by", required=True, help="the person making the link")
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_link)

    q = s.add_parser("unlink", help="retract a link; the history is kept")
    q.add_argument("link_id")
    q.add_argument("--by", required=True)
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_unlink)

    q = s.add_parser("trace", help="everything the store knows about one ID, as JSON")
    q.add_argument("ref", type=_ref, metavar="KIND:ID")
    q.set_defaults(func=_cmd_trace)

    q = s.add_parser("unassigned", help="broker orders and fills nobody linked, and fill gaps")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_unassigned)

    q = s.add_parser("run", help="record runs")
    r_sub = q.add_subparsers(dest="run_command", required=True)
    r = r_sub.add_parser("start")
    r.add_argument("--kind", required=True, help="e.g. pre-market-routine, alpaca-capture")
    r.add_argument("--run-id")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_run_start)
    r = r_sub.add_parser("finish")
    r.add_argument("run_id")
    r.add_argument("--status", required=True, choices=("succeeded", "failed", "unknown"))
    r.add_argument("--detail")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_run_finish)

    q = s.add_parser("event", help="operational events, kept once per key")
    e = q.add_subparsers(dest="event_command", required=True)
    r = e.add_parser("record")
    r.add_argument("--key", required=True, help="stable key; the same key is recorded once")
    r.add_argument("--kind", required=True)
    r.add_argument("--run-id")
    r.add_argument("--file", required=True, help="JSON payload, or - for stdin")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_event)
