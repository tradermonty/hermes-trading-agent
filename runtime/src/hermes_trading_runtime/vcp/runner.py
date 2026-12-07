"""VCP shadow runner: start, poll, stop, deliver (HERMES-07).

One poll, all in Python with no model call inside the deadline:

1. recheck the capability (when a recheck is given) and that the CTS
   revision is still the one the session started with;
2. fetch bars (``data.fetch``) and build the snapshot (``snapshot.py``). A
   failed pre-check or a fetch error is recorded and the judge is not called;
3. run the CTS judge in live mode with the frozen plan copies and a
   persistent claim directory;
4. read the clock *after* the judge returned. An ``ALERT_READY`` more than
   90 s after the confirming bar's close is recorded as ``STALE``
   (``HERMES_DECISION_BUDGET_EXCEEDED``); one decided after the next bar
   closed is ``EXPIRED``; one whose levels differ from the frozen plan is
   ``PLAN_MISMATCH``. Fetching and judging share the one 90 s budget;
5. save the evaluation, its alert and any session end in one transaction.

Crash points and what they leave behind:

* before or during the judge: nothing is saved; the next poll judges again.
  A judge timeout is saved as ``CLI_TIMEOUT``: CTS may have claimed an alert
  it never printed.
* after CTS claimed the alert but before the save: CTS reports the next
  poll as ``DUPLICATE``. Hermes records it with ``LOST_ALERT_SUSPECTED``
  and does not resend: CTS claims before printing, so this window can lose
  an alert but never doubles it. Until CTS offers an evaluation API whose
  result and outbox commit together, no stronger guarantee is claimed. A
  ``DUPLICATE`` after Hermes itself held the alert back is labelled as such.
* after the save, before delivery: the alert waits PENDING in the outbox
  and is delivered on the next ``deliver_pending`` if still before its
  deadline (the close of the bar after the signal bar), else expired.
* during a local write: the file appears only complete (temp file, fsync,
  link). A file already there is accepted only if its bytes match.

Delivery is at-least-once into the local outbox at best; no channel is
promised to deliver exactly once. Nothing here sends orders.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Protocol

from ..market_calendar import Session
from .contract import (
    SKILL_ID,
    TERMINAL,
    Availability,
    EvalOutcome,
    is_notification_candidate,
)
from .shadow_store import ShadowStore, store_dir
from .snapshot import SLOT, FrozenLevels, build_snapshot

DECISION_BUDGET = timedelta(seconds=90)
END_CONDITION = "first of: ALERT_READY issued, INVALIDATED/SKIP/EXPIRED, session close, operator stop"
# Pre-check failures that will not fix themselves within the session.
FATAL_PRECHECK = frozenset({"FEED_MISMATCH", "ADJUSTMENT_MISMATCH", "TIMEFRAME_MISMATCH", "SYMBOL_MISMATCH"})


class SessionBusy(RuntimeError):
    """Another runner holds this session."""


class OutboxConflict(RuntimeError):
    """An outbox file with this event ID exists with other content."""


@dataclass(frozen=True)
class FetchedBars:
    series: dict
    as_of: datetime
    received_at: datetime


class BarSource(Protocol):
    def fetch(self, *, symbol: str, session_date: date, feed: str, adjustment: str) -> FetchedBars: ...


class Evaluator(Protocol):
    def evaluate(self, snapshot: dict, *, mode: str, planner: Path | None = None, screener: Path | None = None,
                 claim_dir: Path | None = None) -> EvalOutcome: ...


class DeliveryChannel(Protocol):
    name: str

    def deliver(self, event_id: str, payload: dict) -> str: ...  # "delivered" | "already_present"


@dataclass
class PollOutcome:
    status: str | None = None
    event_id: str | None = None
    skipped: str | None = None


def alert_event_id(symbol: str, session_date: str, signal_start: str) -> str:
    """Same key as the CTS claim (symbol:session:signal_start), so both sides name one alert alike."""
    return hashlib.sha256(f"{symbol}:{session_date}:{signal_start}".encode()).hexdigest()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse(ts: str) -> datetime:
    value = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError(f"{ts!r} has no UTC offset")
    return value


def _write_once(path: Path, data: bytes, mode: int) -> str:
    """Create *path* with *data* atomically. Existing identical file: already_present."""
    if path.exists():
        if path.read_bytes() == data:
            return "already_present"
        raise OutboxConflict(f"{path} exists with different content")
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        try:
            os.link(tmp, path)  # fails if another writer got there first
        except FileExistsError:
            if path.read_bytes() == data:
                return "already_present"
            raise OutboxConflict(f"{path} exists with different content") from None
    finally:
        os.unlink(tmp)
    return "delivered"


class LocalDelivery:
    """Writes each alert once to ``<state>/outbox/vcp/<event_id>.json`` (0600), never partially."""

    name = "local"

    def __init__(self, state_dir: Path) -> None:
        self.dir = state_dir / "outbox" / "vcp"

    def deliver(self, event_id: str, payload: dict) -> str:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
        return _write_once(self.dir / f"{event_id}.json", data, 0o600)


def _levels_match(result: dict, frozen: FrozenLevels) -> bool:
    try:
        return all(Decimal(str(result[k])) == Decimal(v)
                   for k, v in (("pivot", frozen.pivot), ("stop", frozen.stop), ("max_entry", frozen.max_entry)))
    except (KeyError, InvalidOperation):
        return False


class ShadowRunner:
    def __init__(self, *, store: ShadowStore, availability: Availability, evaluator: Evaluator,
                 data: BarSource, clock: Callable[[], datetime],
                 calendar: Callable[[], Sequence[Session]],
                 recheck: Callable[[], Availability] | None = None) -> None:
        self.store = store
        self.availability = availability
        self.evaluator = evaluator
        self.data = data
        self.clock = clock
        self.calendar = calendar
        self.recheck = recheck

    # -- session lifecycle -------------------------------------------------

    def _keep(self, src: Path, dst: Path, sha: str) -> None:
        if dst.exists():
            if _sha256(dst) != sha:
                raise ValueError(f"{dst} does not match its recorded hash; refusing to reuse it")
            return
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=dst.parent)
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            if _sha256(Path(tmp)) != sha:
                raise ValueError(f"{src} changed while it was copied")
            os.chmod(tmp, 0o400)
            try:
                os.link(tmp, dst)
            except FileExistsError:
                if _sha256(dst) != sha:
                    raise ValueError(f"{dst} does not match its recorded hash") from None
        finally:
            os.unlink(tmp)

    def start(self, *, symbol: str, session: Session, planner: Path, screener: Path, feed: str,
              adjustment: str, levels: dict, plan_id: str | None = None) -> str:
        """Register one symbol/session. Refused unless the capability is AVAILABLE.

        ``levels`` are the frozen pivot, stop and cap. In live mode CTS derives
        its own from the planner and screener; a poll whose CTS levels differ
        is recorded as PLAN_MISMATCH and ends the session, so the stored plan
        is always the one CTS judged.
        """
        self.availability.require()
        frozen = FrozenLevels(**{k: str(levels[k]) for k in ("pivot", "stop", "max_entry", "frozen_at")})
        planner_sha, screener_sha = _sha256(planner), _sha256(screener)
        plan_hash = hashlib.sha256(json.dumps(
            {"planner": planner_sha, "screener": screener_sha, "levels": frozen.to_dict()}, sort_keys=True
        ).encode()).hexdigest()
        plans = store_dir(self.store.state_dir) / "plans" / plan_hash
        plans.mkdir(mode=0o700, parents=True, exist_ok=True)
        kept_planner, kept_screener = plans / "planner.json", plans / "screener.json"
        self._keep(planner, kept_planner, planner_sha)
        self._keep(screener, kept_screener, screener_sha)
        return self.store.add_session(
            symbol=symbol, session_date=session.date.isoformat(),
            session_open=session.open.astimezone(timezone.utc).isoformat(),
            session_close=session.close.astimezone(timezone.utc).isoformat(),
            plan_id=plan_id or f"plan-{plan_hash[:12]}", plan_hash=plan_hash,
            planner_path=str(kept_planner), screener_path=str(kept_screener),
            levels_json=json.dumps(frozen.to_dict(), sort_keys=True), cts_skill=SKILL_ID,
            cts_revision=self.availability.cts_revision or "", feed=feed, adjustment=adjustment,
            end_condition=END_CONDITION,
        )

    def stop(self, session_id: str, reason: str = "operator") -> None:
        self.store.end_session(session_id, reason)

    @contextmanager
    def session_lock(self, session_id: str) -> Iterator[None]:
        locks = store_dir(self.store.state_dir) / "locks"
        locks.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(locks / f"{session_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SessionBusy(f"session {session_id} is being polled by another runner") from exc
            yield
        finally:
            os.close(fd)

    # -- one poll ----------------------------------------------------------

    def poll_once(self, session_id: str) -> PollOutcome:
        with self.session_lock(session_id):
            return self._poll(session_id)

    def _record_local(self, session_id: str, base: dict, origin: str, status: str, reason: str,
                      note: str | None = None, end: bool = False) -> PollOutcome:
        self.store.record_evaluation(session_id, {
            **base, "origin": origin, "status": status, "reason": reason, "note": note,
            "decided_at": self.store.ts(), "notify_candidate": 0,
            "result_json": json.dumps({"status": status, "reason": reason, "note": note}),
        }, end_reason=f"{status}:{reason}" if end else None)
        return PollOutcome(status=status)

    def _poll(self, session_id: str) -> PollOutcome:
        row = self.store.session(session_id)
        if row["state"] != "ACTIVE":
            return PollOutcome(skipped="SESSION_ENDED")
        if self.clock() >= _parse(row["session_close"]):
            self.store.end_session(session_id, "SESSION_CLOSED")
            return PollOutcome(skipped="SESSION_CLOSED")
        started = self.clock()
        base = {"mode": "live", "started_at": self.store.ts(started)}

        # The recheck runs inside the 90 s budget: keep it cheap (revision and
        # git status; leave the dependency probe to start and doctor).
        current = self.recheck() if self.recheck else self.availability
        if not current.enabled:
            # A check that could not run is recorded and retried next poll; a
            # known cause (dirty pin, setting off) ends the session.
            return self._record_local(session_id, base, "hermes_check", "CAPABILITY_UNAVAILABLE",
                                      current.capability.value, current.reason, end=not current.transient)
        if (current.cts_revision or "") != row["cts_revision"]:
            return self._record_local(session_id, base, "hermes_check", "CTS_REVISION_CHANGED",
                                      "REVISION_CHANGED",
                                      f"session started on {row['cts_revision']}, CTS is now {current.cts_revision}",
                                      end=True)

        session = Session(date=date.fromisoformat(row["session_date"]), open=_parse(row["session_open"]),
                          close=_parse(row["session_close"]))
        levels = FrozenLevels(**json.loads(row["levels_json"]))
        try:
            fetched = self.data.fetch(symbol=row["symbol"], session_date=session.date, feed=row["feed"],
                                      adjustment=row["adjustment"])
            base.update(as_of=self.store.ts(fetched.as_of), received_at=self.store.ts(fetched.received_at))
            pre = build_snapshot(symbol=row["symbol"], session=session, calendar_sessions=self.calendar(),
                                 series=fetched.series, levels=levels, as_of=fetched.as_of,
                                 received_at=fetched.received_at, expected_feed=row["feed"],
                                 expected_adjustment=row["adjustment"])
        except Exception as exc:  # noqa: BLE001 - recorded, never silently dropped
            return self._record_local(session_id, base, "hermes_error", "DATA_ERROR", type(exc).__name__,
                                      str(exc)[:500])
        if pre.status != "READY":
            return self._record_local(session_id, base, "hermes_precheck", pre.status, pre.reason or "",
                                      "; ".join(pre.problems) or None, end=pre.reason in FATAL_PRECHECK)

        snapshot_sha = hashlib.sha256(json.dumps(pre.snapshot, sort_keys=True).encode()).hexdigest()
        claim_dir = store_dir(self.store.state_dir) / "claims"
        claim_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            outcome = self.evaluator.evaluate(pre.snapshot, mode="live", planner=Path(row["planner_path"]),
                                              screener=Path(row["screener_path"]), claim_dir=claim_dir)
        except Exception as exc:  # noqa: BLE001 - recorded, never silently dropped
            return self._record_local(
                session_id, base, "hermes_error", "CLI_ERROR", type(exc).__name__,
                f"{exc}"[:400] + "; CTS claim state unknown (LOST_ALERT_SUSPECTED if a DUPLICATE follows)")
        decided = self.clock()  # after the judge: its run time counts against the budget
        result = outcome.result if isinstance(outcome.result, dict) else {"status": "INVALID_OUTPUT"}
        cts_status, cts_reason = str(result.get("status")), result.get("reason")
        status, reason, origin, note = cts_status, cts_reason, "cts", None
        notify = is_notification_candidate(result, mode="live")

        # Parse each signal time on its own, so a valid signal_start survives a
        # broken signal_close_at (it names the CTS claim on later polls).
        signal_start, confirm_close, problems = None, None, []
        for key in ("signal_start", "signal_close_at"):
            if result.get(key) is None:
                continue
            try:
                parsed = _parse(result[key])
            except (TypeError, ValueError) as exc:
                problems.append(f"{key}: {type(exc).__name__}: {exc}")
                continue
            if key == "signal_start":
                signal_start = parsed.isoformat()
            else:
                confirm_close = parsed
        if problems:
            notify = False
            note = "; ".join(problems)[:500]
            if cts_status not in TERMINAL:  # a terminal verdict still ends the session below
                status, reason, origin = "INVALID_OUTPUT", "MALFORMED_CTS_RESULT", "hermes_error"
        if notify and (confirm_close is None or signal_start is None):
            notify, status, reason, origin = False, "INVALID_OUTPUT", "ALERT_WITHOUT_SIGNAL_TIME", "hermes_error"
        latency = (decided - confirm_close).total_seconds() if confirm_close else None

        if notify:
            if decided >= confirm_close + SLOT:
                status, reason, origin, notify = "EXPIRED", "HERMES_NEXT_BAR_CLOSED_BEFORE_DECISION", "hermes_budget", False
            elif decided - confirm_close > DECISION_BUDGET:
                status, reason, origin, notify = "STALE", "HERMES_DECISION_BUDGET_EXCEEDED", "hermes_budget", False
            elif not _levels_match(result, levels):
                status, reason, origin, notify = "PLAN_MISMATCH", "CTS_LEVELS_DIFFER_FROM_FROZEN_PLAN", "hermes_check", False
                note = (f"CTS judged pivot/stop/cap {result.get('pivot')}/{result.get('stop')}/{result.get('max_entry')}, "
                        f"session froze {levels.pivot}/{levels.stop}/{levels.max_entry}")

        event_id = alert_event_id(row["symbol"], row["session_date"], signal_start) if signal_start else None
        if cts_status == "DUPLICATE" and event_id and not self.store.alert_exists(event_id):
            if self.store.suppressed_by_hermes(session_id, signal_start):
                note = "CTS claim left by an alert Hermes held back on an earlier poll (see that evaluation)"
            else:
                note = ("LOST_ALERT_SUSPECTED: CTS had already claimed this alert but Hermes has no saved alert for "
                        "it (likely a crash between the CTS claim and the Hermes save); it is not resent")
        if cts_status == "CLI_TIMEOUT":
            note = ("LOST_ALERT_SUSPECTED: the CTS CLI timed out; in live mode it may have claimed an alert it never "
                    "printed, which would come back as DUPLICATE and is not resent")

        alert = None
        end_reason = None
        if notify:
            payload = {
                "event_id": event_id, "kind": "vcp_shadow_alert", "symbol": row["symbol"],
                "session": row["session_date"], "plan_id": row["plan_id"], "plan_hash": row["plan_hash"],
                "cts_skill": SKILL_ID, "cts_revision": row["cts_revision"], "feed": row["feed"],
                "cts_result": result, "decided_at": self.store.ts(decided),
                "decision_latency_seconds": latency,
                "deliver_by": self.store.ts(confirm_close + SLOT),
                "order_submitted": False,
                "note": "Notification candidate only. Not a trade approval: recheck the executable quote against "
                        "the cap and clear risk independently. Delivery may come up to the deliver_by time, later "
                        "than the decision.",
            }
            alert = {"event_id": event_id, "signal_start": signal_start,
                     "deliver_by": self.store.ts(confirm_close + SLOT),
                     "payload_json": json.dumps(payload, sort_keys=True)}
            end_reason = "ALERT_ISSUED"
        elif status in TERMINAL or status == "PLAN_MISMATCH":
            end_reason = status
        saved = self.store.record_evaluation(session_id, {
            **base, "origin": origin, "status": status, "reason": reason, "note": note,
            "cts_status": cts_status, "cts_reason": cts_reason, "signal_start": signal_start,
            "decided_at": self.store.ts(decided),
            "confirm_bar_close": self.store.ts(confirm_close) if confirm_close else None,
            "decision_latency_seconds": latency, "notify_candidate": int(notify), "exit_code": outcome.exit_code,
            "snapshot_sha256": snapshot_sha, "result_json": json.dumps(result, sort_keys=True, default=str),
        }, alert=alert, end_reason=end_reason)
        # The store may have dropped the alert (session stopped mid-poll).
        return PollOutcome(status=saved["status"], event_id=event_id if saved["alert_kept"] else None)

    # -- outbox ------------------------------------------------------------

    def resume(self) -> dict:
        """On restart: expire every pending alert whose deadline passed. Nothing is revived."""
        now = self.clock()
        expired = 0
        for alert in self.store.alerts("PENDING"):
            if now >= _parse(alert["deliver_by"]):
                try:
                    self.store.mark_expired(alert["event_id"], "deadline passed before resume; not delivered")
                except ValueError:
                    continue  # another process moved it first
                expired += 1
        return {"expired": expired}

    def deliver_pending(self, channel: DeliveryChannel) -> dict:
        report = {"delivered": 0, "expired": 0, "failed": 0, "skipped": 0}
        for alert in self.store.alerts("PENDING"):
            event_id = alert["event_id"]
            try:
                if self.clock() >= _parse(alert["deliver_by"]):
                    self.store.mark_expired(event_id, "deadline passed; not delivered", channel=channel.name)
                    report["expired"] += 1
                    continue
            except ValueError:
                report["skipped"] += 1  # another process moved it first
                continue
            try:
                outcome = channel.deliver(event_id, self.store.payload(alert))
            except Exception as exc:  # noqa: BLE001 - every failure is recorded, then retried until the deadline
                self.store.record_attempt(event_id, channel.name, "failed", f"{type(exc).__name__}: {exc}"[:500])
                report["failed"] += 1
                continue
            try:
                self.store.mark_delivered(event_id, channel.name, outcome)
            except ValueError:
                report["skipped"] += 1  # another deliver run marked it; the file is the same
                continue
            report["delivered"] += 1
        return report
