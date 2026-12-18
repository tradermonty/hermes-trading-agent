"""Small hand-checkable CTS replays. No detector, keys, broker, or network required."""
import csv
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rally_engine as engine  # noqa: E402

# Good Friday (April 18) has no session.
DATES = [f"2025-04-{n:02}" for n in (10, 11, 14, 15, 16, 17, 21, 22, 23, 24, 25)]


def bars(symbol="ABC"):
    return [[symbol, d, 100, 100] for d in DATES]


def signal(i=0, symbol="ABC"):
    return [symbol, "day", True, DATES[i], DATES[i]]


WEEK = ["ABC", "week", True, DATES[5], "2025-04-18"]


class ReplayTests(unittest.TestCase):
    def load(self, prices, signals, start=DATES[0], end=DATES[-1]):
        with TemporaryDirectory() as tmp:
            for name, header, rows in [
                ("prices", "symbol,date,open,close", prices),
                ("signals", "symbol,rule,heat,signal,release", signals),
            ]:
                with (Path(tmp) / f"{name}.csv").open("w", newline="") as f:
                    csv.writer(f).writerows([header.split(","), *rows])
            return engine.load_data(Path(tmp), DATES, start, end)

    def test_weekly_holiday_release_and_next_open(self):
        prices = bars()
        prices[5][3] = 50   # never enter at the signal close
        prices[6][3] = 110
        prices[7][3] = 90
        prices[8][3] = 99
        prices[9][2:] = [90, 125]  # exit at the open
        data = self.load(prices, [WEEK, signal(4)], start=DATES[5])
        out = engine.simulate(data, "week", 3, 10, 36.5)
        trade, = out["trades"]
        self.assertEqual((trade["release"], trade["entry"], trade["exit"]),
                         ("2025-04-18", "2025-04-21", "2025-04-24"))
        self.assertFalse(trade["forced"])
        # $10k short, $19 round trip, $10 per calendar day for three days.
        self.assertEqual(out["nav"], [100000, 98990, 100980, 100070, 100951, 100951])
        self.assertEqual(trade["pnl"], 951)
        self.assertAlmostEqual(out["metrics"]["expectancy"], 9.51)
        self.assertEqual(out["metrics"]["win_rate"], 100)
        self.assertAlmostEqual(out["metrics"]["max_dd"], -1.01)
        self.assertEqual(out["metrics"]["peak_date"], DATES[5])
        self.assertEqual(out["metrics"]["trough_date"], DATES[6])
        self.assertEqual(out["metrics"]["recovery_date"], DATES[7])
        self.assertFalse(engine.simulate(data, "day", 3, 0, 0)["trades"])

    def test_release_on_non_session_start_can_fill_on_first_open(self):
        data = self.load(bars(), [WEEK, signal(5)], start="2025-04-18")
        out = engine.simulate(data, "week", 3, 5, 0)
        self.assertEqual(out["nav"][0], 99995)
        self.assertEqual(out["metrics"]["peak_date"], "2025-04-18")
        self.assertEqual(out["trades"][0]["entry"], DATES[6])
        self.assertFalse(engine.simulate(data, "day", 3, 5, 0)["trades"])

    def test_terminal_cover_and_weekend_carry(self):
        prices = bars()
        prices[2][3] = 120
        data = self.load(prices, [signal()], end=DATES[2])
        out = engine.simulate(data, "day", 20, 10, 36.5)
        trade, = out["trades"]
        self.assertTrue(trade["forced"])
        self.assertAlmostEqual(trade["borrow"], 30)
        self.assertEqual(trade["fees"], 22)
        self.assertEqual(out["nav"], [100000, 99990, 97948])
        self.assertIsNone(out["metrics"]["recovery_date"])
        self.assertEqual(out["metrics"]["peak_date"], DATES[0])
        self.assertEqual(out["metrics"]["trough_date"], DATES[2])
        self.assertEqual(out["metrics"]["win_rate"], 0)

    def test_ten_variants_and_terminal_signal_without_a_fill(self):
        data = self.load(bars(), [signal(), WEEK, signal(-1)])
        for rule in ("day", "week"):
            for hold in (3, 5, 10, 15, 20):
                out = engine.simulate(data, rule, hold, 5, 3)
                trade, = out["trades"]
                index = (1 if rule == "day" else 6) + hold
                self.assertEqual(trade["exit"], DATES[min(index, len(DATES) - 1)])
                self.assertEqual(trade["forced"], index >= len(DATES))
                self.assertAlmostEqual(out["nav"][-1], 100000 + trade["pnl"])
                json.dumps(out, allow_nan=False)

    def test_sizing_capacity_symbol_order_and_no_pyramiding(self):
        symbols = "IHGFEDCBA"
        prices = [b for s in symbols for b in bars(s)]
        signals = [signal(0, s) for s in symbols] + [signal(1, "A"), signal(3, "I")]
        out = engine.simulate(self.load(prices, signals), "day", 3, 10, 0)
        self.assertEqual([t["symbol"] for t in out["trades"]], list("ABCDEFGHI"))
        self.assertEqual(out["metrics"]["skipped"], 2)
        # Eight $10 opening charges affect next size, same-day exit charges don't.
        self.assertEqual(out["trades"][-1]["notional"], 9992)
        self.assertEqual(out["trades"][-1]["entry"], DATES[4])

    def test_future_changes_do_not_affect_past_marks_or_closed_trades(self):
        prices = bars()
        before = engine.simulate(self.load(prices, [signal(), signal(4)]), "day", 3, 5, 3)
        prices[7][3] = 200
        after = engine.simulate(self.load(prices, [signal(), signal(4), signal(9)]), "day", 3, 5, 3)
        self.assertNotEqual(before["nav"][7], after["nav"][7])
        for key in ("nav", "dd"):
            self.assertEqual(before[key][:7], after[key][:7])
        self.assertEqual(before["trades"][0], after["trades"][0])

    def test_empty_and_non_heat_events_are_not_trades(self):
        cold = signal()
        cold[2] = False
        for events in ([], [cold], [WEEK]):
            out = engine.simulate(self.load(bars(), events), "day", 3, 5, 3)
            self.assertEqual(out["nav"], [100000] * len(DATES))
            self.assertEqual(out["metrics"]["max_dd"], 0)
            for key in ("win_rate", "expectancy", "sharpe", "recovery_date"):
                self.assertIsNone(out["metrics"][key])

    def test_overlapping_entries_are_skipped_even_when_capacity_is_available(self):
        data = self.load(bars(), [signal(), signal(1)])
        out = engine.simulate(data, "day", 3, 5, 0)
        self.assertEqual(out["metrics"]["trade_count"], 1)
        self.assertEqual(out["metrics"]["skipped"], 1)

    def test_invalid_parameters_and_exhausted_equity_fail_closed(self):
        prices = bars()
        prices[1][3] = 1100
        data = self.load(prices, [signal()])
        for params in (("day", 7, 0, 0), ("daily", 3, 0, 0), ("day", 3, -1, 0),
                       ("day", 3, 5, float("nan"))):
            with self.assertRaisesRegex(ValueError, "Unsupported|costs"):
                engine.simulate(data, *params)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            engine.simulate(data, "day", 3, 0, 0)

    def test_bad_inputs_and_missing_marks_fail_closed(self):
        prices = bars()
        for value in ("NaN", "inf", -1, 0):
            prices[1][2] = value
            with self.assertRaises(ValueError):
                self.load(prices, [signal()])
        for events in ([signal(), signal()], [WEEK[:-1] + [DATES[5]]]):
            with self.assertRaises(ValueError):
                self.load(bars(), events)
        with self.assertRaises(ValueError):
            self.load(bars() + [bars()[0]], [])
        prices = bars()
        del prices[2]
        sparse = self.load(prices + bars("DEF"), [signal()])
        with self.assertRaisesRegex(ValueError, "Missing price"):
            engine.simulate(sparse, "day", 3, 0, 0)
