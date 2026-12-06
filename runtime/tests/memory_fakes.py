"""A test-only stand-in for trader-memory-core, plus capture helpers for HERMES-05b.

``FakeMemory`` mimics the parts of the pinned lifecycle the bridge uses:
``open-position`` needs ENTRY_READY and appends one ACTIVE ledger entry;
``trim`` needs ACTIVE / PARTIALLY_CLOSED, appends one entry and lowers
``shares_remaining``; neither has an event id. ``stop_before`` /
``stop_after`` raise ``Stop`` (a BaseException, like a killed process) on
the chosen call, before or after the thesis is changed.
"""
from __future__ import annotations

import copy

from hermes_trading_runtime.memory_client import MemoryError_, ThesisNotFound


class Stop(BaseException):
    """The process was stopped mid-call (test only)."""


def thesis(thesis_id: str = "th_ficta_test_001", status: str = "ENTRY_READY") -> dict:
    return {"thesis_id": thesis_id, "ticker": "FICTA", "status": status,
            "status_history": [{"status": "IDEA", "at": "2026-12-01T00:00:00+00:00", "reason": "registered"},
                               {"status": "ENTRY_READY", "at": "2026-12-01T01:00:00+00:00", "reason": "test"}],
            "entry": {"target_price": 12.5, "actual_price": None, "actual_date": None},
            "exit": {"stop_loss": 11.0}, "position": None, "updated_at": "2026-12-01T01:00:00+00:00"}


class FakeMemory:
    def __init__(self, *theses: dict) -> None:
        self.theses = {t["thesis_id"]: copy.deepcopy(t) for t in theses}
        self.calls: list[tuple[str, str, dict]] = []
        self.stop_before: int | None = None  # 1-based index of the write call to stop on
        self.stop_after: int | None = None
        self.refuse: str | None = None
        self.fail_after_write: int | None = None  # changes the thesis, then reports an error
        self.unreadable = False
        self._writes = 0

    def get(self, thesis_id: str) -> dict:
        if self.unreadable:
            raise MemoryError_("memory dir unreadable (test)")
        if thesis_id not in self.theses:
            raise ThesisNotFound(f"Thesis not found: {thesis_id}")
        return copy.deepcopy(self.theses[thesis_id])

    def list_ticker(self, ticker: str) -> list[dict]:
        if self.unreadable:
            raise MemoryError_("memory dir unreadable (test)")
        return [{"thesis_id": t["thesis_id"], "status": t["status"], "ticker": t["ticker"]}
                for t in self.theses.values() if t["ticker"].upper() == ticker.upper()]

    def _write(self, name: str, thesis_id: str, args: dict, change) -> None:  # noqa: ANN001
        self._writes += 1
        if self.stop_before == self._writes:
            raise Stop(f"stopped before {name}")
        if self.refuse:
            raise MemoryError_(self.refuse)
        if thesis_id not in self.theses:
            raise MemoryError_(f"ERROR: Thesis not found: {thesis_id}")
        change(self.theses[thesis_id])
        self.calls.append((name, thesis_id, args))
        if self.stop_after == self._writes:
            raise Stop(f"stopped after {name}")
        if self.fail_after_write == self._writes:
            raise MemoryError_("index save failed after the thesis was written (test)")

    def open_position(self, thesis_id: str, *, shares: str, price: str, actual_date: str, reason: str) -> None:
        def change(t: dict) -> None:
            if t["status"] != "ENTRY_READY":
                raise MemoryError_(f"open_position() requires ENTRY_READY status, got {t['status']}")
            t["status"] = "ACTIVE"
            t["entry"]["actual_price"] = float(price)
            t["entry"]["actual_date"] = actual_date
            t["position"] = {"shares": float(shares), "shares_remaining": float(shares)}
            t["status_history"].append({"status": "ACTIVE", "at": actual_date, "reason": reason})

        self._write("open_position", thesis_id, {"shares": shares, "price": price, "date": actual_date}, change)

    def trim(self, thesis_id: str, *, shares_sold: str, price: str, date: str, reason: str) -> None:
        def change(t: dict) -> None:
            if t["status"] not in ("ACTIVE", "PARTIALLY_CLOSED"):
                raise MemoryError_(f"Can only trim ACTIVE or PARTIALLY_CLOSED thesis, current status: {t['status']}")
            left = round(t["position"]["shares_remaining"] - float(shares_sold), 8)
            if left < 0:
                raise MemoryError_("shares_sold must be <= shares_remaining")
            t["position"]["shares_remaining"] = left
            t["status"] = "CLOSED" if left == 0 else "PARTIALLY_CLOSED"
            t["status_history"].append({"status": t["status"], "at": date, "reason": reason,
                                        "shares_sold": float(shares_sold), "price": float(price)})

        self._write("trim", thesis_id, {"shares_sold": shares_sold, "price": price, "date": date}, change)
