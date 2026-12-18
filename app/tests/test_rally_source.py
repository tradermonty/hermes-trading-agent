"""No network or CTS installation required. Exercise the actual subprocess boundary."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rally_source as source  # noqa: E402
import skillrun  # noqa: E402


SCANNER = """
import hashlib, json, os, sys
from pathlib import Path
args = sys.argv
def arg(key):
    return args[args.index(key)+1]

out = Path(arg('--out'))
out.mkdir()
assert not any(k in os.environ for k in ('API_SERVER_KEY', 'APCA_API_SECRET_KEY', 'FINVIZ_API_KEY'))
if '--fmp' in args:
    assert os.environ['FMP_API_KEY'] == 'private-test-value'
    assert 'private-test-value' not in args and arg('--start-year') == '2020'
    prices = out / 'prices.csv'
    prices.write_text(Path('fmp.csv').read_text())
    kind = 'FMP'
else:
    assert 'FMP_API_KEY' not in os.environ
    prices = Path(arg('--prices'))
    kind = 'CSV'
(out/'status.csv').write_text('symbol,kind\\nSPY,ETF\\n')
(out/'excluded.csv').write_text('symbol,reason\\nAMD,no data\\n')
(out/'signals.csv').write_text('symbol,rule,heat,signal,release\\nSPY,day,True,2020-12-28,2020-12-28\\n')
sha = lambda f: hashlib.sha256(Path(f).read_bytes()).hexdigest()
(out/'summary.json').write_text(json.dumps(dict(
    requested=2,valid=1,excluded=1,source=kind,cutoff=arg('--as-of'),
    last_session=arg('--as-of'),week_cutoff='2020-12-25',input_sha256=sha(prices),
    sessions_sha256=sha(arg('--sessions')),universe_sha256=sha(arg('--universe')))))
"""


class SourceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "batch"
        self.work.mkdir()
        self.start, self.end = "2020-12-28", "2020-12-31"
        skill = self.root / "skills/failed-rally-screener"
        (skill / "scripts").mkdir(parents=True)
        (skill / "assets").mkdir()
        (skill / "SKILL.md").touch()
        for name in source.SCRIPTS:
            (skill / "scripts" / name).touch()
        self.scanner = skill / "scripts/screen_failed_rally.py"
        self.scanner.write_text(SCANNER)
        days = [date(2020, 1, 1) + timedelta(days=i) for i in range(366)]
        self.days = [str(d) for d in days if d.weekday() < 5]
        (skill / "assets/sessions.csv").write_text(
            "date,close_et\n" + "".join(f"{day},16:00\n" for day in self.days))
        (skill / "assets/universe.csv").write_text("symbol,kind\nSPY,ETF\nAMD,Stock\n")
        self.csv = self.root / "failed-rally-prices.csv"
        self.bars = "symbol,date,open,high,low,close\n" + "".join(
            f"SPY,{d},90,92,89,91\n" for d in self.days)
        self.csv.write_text(self.bars)
        for context in (
            patch.multiple(skillrun, PY=Path(sys.executable), REPO=self.root, RUN=self.root),
            patch.dict(os.environ, FMP_API_KEY="private-test-value", FINVIZ_API_KEY="unused",
                       API_SERVER_KEY="secret", APCA_API_SECRET_KEY="secret"),
        ):
            context.start()
            self.addCleanup(context.stop)

    def prepare(self, kind="CSV"):
        return asyncio.run(source.prepare(self.work, self.start, self.end, kind))

    def test_csv_snapshot_and_evaluation(self):
        self.csv.write_text(self.bars.lower().replace("spy", "spy ") + "AMD,2020-12-31,0,0,0,0\n")
        self.assertEqual(source.available(), dict(ready=True, requested=2, csv=True, fmp=True,
                                                 earliest=self.days[140], latest=self.end))
        data, meta = self.prepare()
        self.assertEqual((self.work / "input.csv").read_bytes(), self.csv.read_bytes())
        self.assertEqual(meta["excluded_symbols"], ["AMD"])
        self.assertEqual(meta["first_session"], self.start)
        self.assertEqual(meta["last_session"], self.end)
        self.assertEqual(len(meta["skill_sha"]), 64)
        self.assertEqual(data.entries[("day", 1)], [("SPY", self.start)])
        self.assertNotIn(("AMD", self.end), data.bars)

    def test_fmp_separate_environment(self):
        (self.work / "fmp.csv").write_text(self.bars)
        _, meta = self.prepare("FMP")
        self.assertEqual(meta["source"], "FMP")
        self.assertNotIn("private-test-value", str(meta))

    def test_reject_wrong_hash(self):
        self.scanner.write_text(SCANNER.replace("sha(prices)", "'wrong'"))
        with self.assertRaisesRegex(source.SourceError, "invalid_output"):
            self.prepare()

    def test_reject_ambiguous_prices(self):
        self.csv.write_text(self.bars.replace("high", "open"))
        with self.assertRaisesRegex(source.SourceError, "invalid_output"):
            self.prepare()

    def test_early_close_excludes_open_session(self):
        schedule = self.root / "skills/failed-rally-screener/assets/sessions.csv"
        schedule.write_text(schedule.read_text().replace("2020-12-31,16:00", "2020-12-31,13:00"))
        with patch.object(source, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2020, 12, 31, 12, 59, tzinfo=source.ET)
            self.assertEqual(source.available()["latest"], "2020-12-30")
            clock.now.return_value = datetime(2020, 12, 31, 13, 0, tzinfo=source.ET)
            self.assertEqual(source.available()["latest"], "2020-12-31")

    def test_no_fallback_and_no_incomplete_range(self):
        self.csv.unlink()
        with self.assertRaisesRegex(source.SourceError, "csv_missing"):
            self.prepare()
        os.environ.pop("FMP_API_KEY")
        with self.assertRaisesRegex(source.SourceError, "fmp_missing"):
            self.prepare("FMP")
        for end in ("2021-01-05", "bad", self.start):
            self.end = end
            with self.assertRaisesRegex(source.SourceError, "invalid_range"):
                self.prepare()
        self.assertFalse((self.work / "screen").exists())

    def test_insufficient_warmup(self):
        self.csv.write_text("symbol,date,open,high,low,close\n" + f"SPY,{self.end},90,92,89,91\n")
        with self.assertRaisesRegex(source.SourceError, "coverage"):
            self.prepare()

    def test_safe_errors_and_timeout(self):
        self.scanner.write_text('raise SystemExit("sensitive information")')
        with self.assertRaisesRegex(source.SourceError, "^screen_failed$"):
            self.prepare()
        self.scanner.write_text("import time; time.sleep(20)")
        with patch.object(skillrun, "LIMIT", 0.1):
            with self.assertRaisesRegex(source.SourceError, "^timeout$"):
                self.prepare()
