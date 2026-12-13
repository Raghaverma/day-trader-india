"""The Nifty 50's day: NSE's own close from the recorder's file (archive/nse-index), and the report's previous close
taken from the session before, not from Yahoo's "chartPreviousClose" (which for ^NSEI often lags a session)."""

import datetime
import gzip
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from _load import ROOT

sys.path.insert(0, os.path.join(ROOT, "autopilot"))
import autopilot_common as ac  # noqa: E402
import journal  # noqa: E402
import market  # noqa: E402
import report  # noqa: E402

nc = ac.nc
HEAD = ("Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Points Change,"
        "Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield\n")
# NSE's own rows (ind_close_all_08122026.csv): the Nifty closed +0.05% on 8 Dec 2026; Yahoo's figure read +0.90%
NIFTY_1208 = "Nifty 50,08-12-2026,25885.15,26142.05,25873.95,25935.35,14.15,.05,358568264,35722.1,21.13,3.18,1.32\n"
NIFTY_1207 = "Nifty 50,07-12-2026,25700.1,25950.4,25690.2,25921.2,222.3,.87,1,1,1,1,1\n"
VIX_1208 = "India VIX,08-12-2026,14.96,14.96,14.0075,14.43,-0.53,-3.53,-,-,-,-,-\n"
BROKEN = "Nifty Bank,08-12-2026,1,1,1,-,-,-,-,-,-,-,-\n"


def epoch(ist):
    t = datetime.datetime.strptime(ist, "%Y-%m-%d %H:%M") - datetime.timedelta(hours=5, minutes=30)
    return int(t.replace(tzinfo=datetime.timezone.utc).timestamp())


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)

    def write_index(self, day, *rows):
        folder = os.path.join(self.home, "archive", "nse-index")
        os.makedirs(folder, exist_ok=True)
        with gzip.open(os.path.join(folder, day + ".csv.gz"), "wt", encoding="utf-8") as fh:
            fh.write(HEAD + "".join(rows))


class NseIndexClose(Base):
    def test_reads_nse_close_and_the_session_before(self):
        self.write_index("2026-12-08", VIX_1208, NIFTY_1208)
        m = market.nse_index_close(self.home, "2026-12-08")
        self.assertEqual((m["close"], m["prev_close"], m["pct"], m["source"]), (25935.35, 25921.2, 0.0005, "nse"))

    def test_pct_is_nse_own_change_so_no_double_rounding(self):
        self.write_index("2026-12-07", NIFTY_1207)          # 25921.2 / 25698.9 - 1 = 0.8650...%: NSE prints .87
        self.assertEqual(journal.nifty_pct_of(self.home, "2026-12-07", {}), 0.87)

    def test_change_column_blank_falls_back_to_the_close(self):
        self.write_index("2026-12-08", NIFTY_1208.replace(",14.15,.05,", ",14.15,-,"))
        self.assertAlmostEqual(market.nse_index_close(self.home, "2026-12-08")["pct"], 25935.35 / 25921.2 - 1,
                               places=6)

    def test_none_without_the_file_the_row_or_numbers(self):
        self.assertIsNone(market.nse_index_close(self.home, "2026-12-08"))
        self.write_index("2026-12-08", VIX_1208, BROKEN)
        self.assertIsNone(market.nse_index_close(self.home, "2026-12-08"))               # no Nifty 50 row
        self.assertIsNone(market.nse_index_close(self.home, "2026-12-08", "Nifty Bank"))   # "-" for numbers

    def test_a_damaged_file_is_none_not_an_error(self):
        folder = os.path.join(self.home, "archive", "nse-index")
        os.makedirs(folder)
        with open(os.path.join(folder, "2026-12-08.csv.gz"), "wb") as fh:
            fh.write(b"not gzip")
        self.assertIsNone(market.nse_index_close(self.home, "2026-12-08"))


class PrevSession(Base):
    def test_skips_the_weekend(self):
        self.assertEqual(market.prev_session(self.home, datetime.date(2026, 12, 7)), datetime.date(2026, 12, 4))
        self.assertEqual(market.prev_session(self.home, datetime.date(2026, 12, 9)), datetime.date(2026, 12, 8))

    def test_skips_an_nse_holiday(self):
        hol, _years = nc.load_holidays(None, os.path.join(self.home, "state"))
        day = next(datetime.date.fromisoformat(d) for d in sorted(hol)
                   if datetime.date.fromisoformat(d).weekday() < 4
                   and nc.trading_day(datetime.date.fromisoformat(d) + datetime.timedelta(days=1), hol)[0])
        got = market.prev_session(self.home, day + datetime.timedelta(days=1))
        self.assertLess(got, day)
        self.assertTrue(nc.trading_day(got, hol)[0])


class NiftyMove(Base):
    """The report at 15:35 on 9 Dec 2026: Yahoo's last price, and a previous close that must be 8 Dec's."""

    def chart(self, daily_fails=False, meta_fails=False):
        def fake(rng, interval, timeout=15):
            if interval == "5m":
                if meta_fails:
                    raise OSError("no network")
                # chartPreviousClose as Yahoo really had it: 7 Dec's close, a session stale
                return {"meta": {"regularMarketPrice": 25963.35, "chartPreviousClose": 25921.2}}
            if daily_fails:
                raise OSError("no network")
            return {"timestamp": [epoch("2026-12-04 09:15"), epoch("2026-12-08 09:15"), epoch("2026-12-09 09:15")],
                    "indicators": {"quote": [{"close": [25698.9, 25935.35, None]}]}}
        return mock.patch.object(report, "_chart", side_effect=fake)

    def test_previous_close_from_nse_file_of_the_session_before(self):
        self.write_index("2026-12-08", NIFTY_1208)
        with self.chart():
            m = report.nifty_move(self.home, "2026-12-09")
        self.assertEqual((m["close"], m["prev_close"], m["prev_from"]), (25963.35, 25935.35, "nse"))
        self.assertAlmostEqual(m["pct"], 25963.35 / 25935.35 - 1, places=6)

    def test_previous_close_from_yahoo_daily_bars_without_the_file(self):
        with self.chart():
            m = report.nifty_move(self.home, "2026-12-09")
        self.assertEqual((m["prev_close"], m["prev_from"]), (25935.35, "yahoo daily"))

    def test_chart_previous_close_only_as_the_last_resort(self):
        with self.chart(daily_fails=True):
            m = report.nifty_move(self.home, "2026-12-09")
        self.assertEqual((m["prev_close"], m["prev_from"]), (25921.2, "yahoo meta"))
        with self.chart():
            m = report.nifty_move()                                   # no home, no day: the old behaviour
        self.assertEqual((m["prev_close"], m["prev_from"]), (25921.2, "yahoo meta"))

    def test_none_when_yahoo_is_down(self):
        with self.chart(meta_fails=True):
            self.assertIsNone(report.nifty_move(self.home, "2026-12-09"))


class Benchmark(Base):
    def test_nse_file_for_the_day_wins_even_for_a_late_report(self):
        self.write_index("2026-12-08", NIFTY_1208)
        m = report.benchmark(self.home, "2026-12-08", None, index_move=False)
        self.assertEqual((m["close"], m["source"]), (25935.35, "nse"))

    def test_without_the_file(self):
        self.assertIsNone(report.benchmark(self.home, "2026-12-08", None, index_move=False))
        fake = {"close": 1.0, "prev_close": 1.0, "pct": 0.0}
        self.assertEqual(report.benchmark(self.home, "2026-12-08", None, index_move=lambda: fake), fake)


class JournalNifty(Base):
    def test_nse_close_over_the_report_figure(self):
        rep = {"benchmark": {"close": 25931.2, "prev_close": 25698.9, "pct": 0.00904}}
        self.assertEqual(journal.nifty_pct_of(self.home, "2026-12-08", rep), 0.9)          # Yahoo's, until NSE's
        self.write_index("2026-12-08", NIFTY_1208)
        self.assertEqual(journal.nifty_pct_of(self.home, "2026-12-08", rep), 0.05)         # NSE's own +0.05%
        self.assertIsNone(journal.nifty_pct_of(self.home, "2026-12-09", {"benchmark": None}))


if __name__ == "__main__":
    unittest.main()
