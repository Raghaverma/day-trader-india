"""The archive's provenance and the backfill (autopilot/backfill.py, market.write_day): every file says its source, a
better source replaces a worse one and the old copy is kept, nothing that fails the checks goes in, Kite is never
quietly replaced by Yahoo, and the archive check finds what is wrong."""

import datetime
import gzip
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from _load import ROOT

sys.path.insert(0, os.path.join(ROOT, "autopilot"))
import autopilot_common as ac  # noqa: E402
import backfill  # noqa: E402
import market  # noqa: E402
from test_kite import FakeKite  # noqa: E402

nc = ac.nc
DAY = "2026-11-20"
SAT_EVENING = datetime.datetime(2026, 11, 21, 14, 0)     # 19:30 IST, Saturday: outside any session


def epoch(day, hhmm):
    d = datetime.date.fromisoformat(day)
    t = datetime.datetime.combine(d, datetime.time(int(hhmm[:2]), int(hhmm[3:])))
    return int((nc.to_utc(t) - datetime.datetime(1970, 1, 1)).total_seconds())


def minute_bars(day, start="09:15", end="15:15", base=100.0, vol=10):
    """[(epoch, o, h, l, c, v)] every minute from start up to (not including) end."""
    out, t, stop = [], epoch(day, start), epoch(day, end)
    while t < stop:
        out.append([t, base, base + 1, base - 1, base + 0.5, vol])
        t += 60
    return out


def five_from(bars1):
    return [[t, o, h, l, c, v] for t, (o, h, l, c, v) in sorted(backfill.aggregate_5m(bars1).items())]


def chart(bars, source=None):
    meta = {"dataSource": source} if source else {}
    return {"chart": {"result": [{"meta": meta, "timestamp": [b[0] for b in bars], "indicators": {"quote": [{
        "open": [b[1] for b in bars], "high": [b[2] for b in bars], "low": [b[3] for b in bars],
        "close": [b[4] for b in bars], "volume": [b[5] for b in bars]}]}}]}}


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, iv, day, sym):
        return market.read_day(market.archive_path(self.home, iv, day, sym))


class Provenance(Home):
    def test_a_better_source_replaces_a_worse_one_and_the_old_copy_is_kept(self):
        y = minute_bars(DAY, end="15:15")
        self.assertEqual(market.write_day(self.home, "INFY", "1m", DAY, y, "t1"), "written")
        self.assertEqual(self.read("1m", DAY, "INFY")["source"], "yahoo")
        k = minute_bars(DAY, end="15:30", base=101)
        self.assertEqual(market.write_day(self.home, "INFY", "1m", DAY, k, "t2", "kite"), "replaced")
        doc = self.read("1m", DAY, "INFY")
        self.assertEqual((doc["source"], len(doc["bars"])), ("kite", 375))
        old = market.read_day(market.superseded_path(self.home, "1m", DAY, "INFY", "yahoo"))
        self.assertEqual((old["source"], len(old["bars"])), ("yahoo", 360))

    def test_a_worse_source_never_replaces_a_better_one_even_with_more_bars(self):
        market.write_day(self.home, "INFY", "1m", DAY, minute_bars(DAY, end="12:00"), "t1", "kite")
        self.assertFalse(market.write_day(self.home, "INFY", "1m", DAY, minute_bars(DAY), "t2", "yahoo"))
        self.assertEqual(self.read("1m", DAY, "INFY")["source"], "kite")

    def test_same_source_keeps_the_fuller_copy_and_bars_are_cleaned(self):
        bars = minute_bars(DAY, end="10:00")
        self.assertEqual(market.write_day(self.home, "INFY", "1m", DAY, bars, "t1"), "written")
        self.assertFalse(market.write_day(self.home, "INFY", "1m", DAY, bars[:10], "t2"))
        messy = list(reversed(bars)) + [list(bars[0])] + minute_bars(DAY, start="10:00", end="10:05")
        self.assertEqual(market.write_day(self.home, "INFY", "1m", DAY, messy, "t3"), "written")
        ts = [b[0] for b in self.read("1m", DAY, "INFY")["bars"]]
        self.assertEqual(ts, sorted(set(ts)))
        self.assertEqual(len(ts), 50)

    def test_the_archive_run_records_each_source(self):
        bars = minute_bars(DAY, end="09:30")
        out = market.archive(self.home, ["INFY"], lambda s, i, r, p: chart(bars, "kite"), [("1m", "5d", None)],
                             sleep=lambda s: None)
        self.assertEqual((out["sources"], out["written"]), ({"kite": 1}, 1))
        self.assertEqual(self.read("1m", DAY, "INFY")["source"], "kite")

    def test_opening_volume_leaves_out_0915_so_both_sources_measure_the_same(self):
        five = five_from(minute_bars(DAY, end="09:30", vol=10))
        self.assertEqual(market.or_volume(five), 100)          # 09:20 and 09:25: 2 bars x 5 minutes x 10
        five[0][5] = 999999                                    # Kite's 09:15 bar has volume; Yahoo's does not
        self.assertEqual(market.or_volume(five), 100)


class Checks(unittest.TestCase):
    def test_a_clean_day_has_no_hard_problems_and_names_the_missing_minutes(self):
        c = backfill.check_bars(minute_bars(DAY, end="15:15"), "1m", DAY)
        self.assertEqual(c["hard"], {})
        self.assertEqual(c["missing"][0], "15:15")
        self.assertEqual(len(c["missing"]), 15)

    def test_hard_problems_are_found(self):
        bars = minute_bars(DAY, end="09:20")
        bars.append([bars[-1][0] + 30, 100, 101, 99, 100, 1])           # off the minute grid
        bars.append([epoch(DAY, "15:40"), 100, 101, 99, 100, 1])        # after the close
        bars.append([epoch("2026-11-19", "10:00"), 100, 101, 99, 100, 1])   # another day, and out of order
        bars.append([epoch(DAY, "10:00"), 100, 99, 101, 100, 1])        # high below low
        bars.append([epoch(DAY, "10:01"), 100, 101, 99, 100, -5])       # negative volume
        hard = backfill.check_bars(bars, "1m", DAY)["hard"]
        for k in ("off_grid", "off_session", "off_day", "unsorted", "bad_ohlc", "bad_volume"):
            self.assertIn(k, hard)

    def test_an_index_may_have_its_closing_bar_at_1530(self):
        bars = minute_bars(DAY, end="09:20") + [[epoch(DAY, "15:30"), 1, 1, 1, 1, 0]]
        self.assertIn("off_session", backfill.check_bars(bars, "1m", DAY)["hard"])
        self.assertEqual(backfill.check_bars(bars, "1m", DAY, index=True)["hard"], {})

    def test_what_needs_fetching(self):
        self.assertEqual(backfill.needs(None, "1m", "kite"), "missing")
        self.assertEqual(backfill.needs({"source": "yahoo", "bars": [1] * 362}, "1m", "kite"), "upgrade from yahoo")
        self.assertTrue(backfill.needs({"source": "kite", "bars": [1] * 100}, "1m", "kite").startswith("short"))
        self.assertIsNone(backfill.needs({"source": "kite", "bars": [1] * 375}, "1m", "kite"))
        self.assertIsNone(backfill.needs({"source": "yahoo", "bars": [1] * 100}, "1m", "yahoo"))

    def test_sessions_skip_weekends_and_holidays(self):
        # Saturday 28 Nov: the last four sessions, without Guru Nanak Jayanti on Tuesday 24 Nov
        days = backfill.sessions(datetime.datetime(2026, 11, 28, 6, 0), 4)
        self.assertEqual(days, ["2026-11-23", "2026-11-25", "2026-11-26", "2026-11-27"])

    def test_the_quiet_window(self):
        self.assertTrue(backfill.in_quiet_window(datetime.datetime(2026, 11, 23, 4, 0)))      # 09:30 IST Monday
        self.assertFalse(backfill.in_quiet_window(datetime.datetime(2026, 11, 23, 12, 0)))    # 17:30 IST
        self.assertFalse(backfill.in_quiet_window(datetime.datetime(2026, 11, 21, 4, 0)))     # Saturday

    def test_yahoo_spans_stay_inside_one_request(self):
        days = ["2026-11-02", "2026-11-03", "2026-11-06", "2026-11-09", "2026-11-12"]
        self.assertEqual(backfill.windows(days, "1m", "yahoo"),
                         [("2026-11-02", "2026-11-06"), ("2026-11-09", "2026-11-12")])
        self.assertEqual(backfill.windows(days, "1m", "kite"), [("2026-11-02", "2026-11-12")])


class Bars(Home):
    def todo(self, syms=("INFY",), days=(DAY,), iv="1m"):
        return [(iv, s, list(days), {d: "missing" for d in days}) for s in syms]

    def test_only_the_planned_days_are_written_and_bad_days_are_rejected(self):
        good = minute_bars(DAY, end="15:30")
        bad = minute_bars("2026-11-19", end="15:30")
        bad[5][2] = 1                                                   # high far below the open
        fake = lambda s, iv, a, b: chart(good + bad + minute_bars("2026-11-18", end="10:00"), "kite")
        rec = backfill.backfill_bars(self.home, self.todo(days=("2026-11-19", DAY)), "kite", SAT_EVENING,
                                     fetchers={"kite": fake})
        self.assertEqual(rec["written"], 1)
        self.assertEqual([r["day"] for r in rec["rejected"]], ["2026-11-19"])
        self.assertIsNone(self.read("1m", "2026-11-18", "INFY"))       # not planned: not touched
        self.assertIsNone(self.read("1m", "2026-11-19", "INFY"))

    def test_one_symbol_failing_never_stops_the_rest_and_empty_days_are_named(self):
        def fake(s, iv, a, b):
            if s == "TCS":
                raise RuntimeError("Kite did not answer")
            return chart(minute_bars(DAY, end="15:30"), "kite")
        rec = backfill.backfill_bars(self.home, self.todo(syms=("TCS", "INFY"), days=("2026-11-19", DAY)), "kite",
                                     SAT_EVENING, fetchers={"kite": fake})
        self.assertEqual(rec["written"], 1)
        self.assertEqual(list(rec["failed"]), ["1m TCS 2026-11-19..2026-11-20"])
        self.assertIn("2026-11-19", rec["empty"])

    def test_kite_is_never_quietly_replaced_by_yahoo(self):
        with mock.patch.object(nc, "kite_answer", return_value=None):
            with self.assertRaises(RuntimeError) as e:
                backfill.fetch_kite("INFY", "1m", 0, 1)
        self.assertIn("nothing written", str(e.exception))
        with mock.patch.object(nc, "kite_answer", return_value=json.dumps(chart([], None))):
            with self.assertRaises(RuntimeError):
                backfill.fetch_kite("INFY", "1m", 0, 1)

    def test_the_command_refuses_in_the_session_and_without_a_login(self):
        out = backfill.main(["--home", self.home, "bars", "--symbols", "INFY", "--sessions", "2"],
                            now_utc=datetime.datetime(2026, 11, 23, 4, 0))
        self.assertEqual(out, 2)
        with mock.patch.object(nc, "kite_session", return_value=None):
            out = backfill.main(["--home", self.home, "bars", "--symbols", "INFY", "--sessions", "2"],
                                now_utc=SAT_EVENING)
        self.assertEqual(out, 2)
        self.assertFalse(os.path.isdir(os.path.join(self.home, "archive", "1m")))

    def test_a_run_is_recorded_and_checked(self):
        fake = lambda s, iv, a, b: chart(minute_bars(DAY, end="15:30") if iv == "1m"
                                         else five_from(minute_bars(DAY, end="15:30")), "kite")
        out = backfill.main(["--home", self.home, "bars", "--symbols", "INFY", "--sessions", "1"],
                            now_utc=SAT_EVENING, fetchers={"kite": fake})
        self.assertEqual(out, 0)
        runs = os.listdir(os.path.join(self.home, "archive", "runs"))
        rec = ac.read_json(os.path.join(self.home, "archive", "runs", runs[0]))
        self.assertEqual((rec["written"], rec["universe_basis"], rec["verify"]["ok"]), (2, "current", True))
        again = backfill.plan(self.home, [DAY], ["1m", "5m"], ["INFY"], "kite", SAT_EVENING)[0]
        self.assertEqual(again, [])                                      # nothing left to do: safe to repeat


class ThroughKite(Home):
    """The real Kite path (nse_common.kite_answer) against the fake Kite from test_kite."""

    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {"NSE_TRADER_HOME": self.home, "NSE_TEST_MODE": "1"})
        self.env.start()
        os.environ.pop(nc.DATA_ENV, None)
        nc._KITE.update(session=None, instruments=None, daily={}, said=False, http=FakeKite(),
                        sleep=lambda s: None, error=None, last={})
        nc.write_json(os.path.join(self.home, "kite-session.json"),
                      {"api_key": "key1", "access_token": "tok", "user_id": "AB1234",
                       "expires_at": "2026-11-22T00:30:00Z"})

    def tearDown(self):
        nc._KITE.update(session=None, instruments=None, daily={}, http=None, said=False)
        self.env.stop()
        super().tearDown()

    def test_bars_from_kite_are_filed_as_kite(self):
        market.write_day(self.home, "RELIANCE", "1m", "2026-11-19", minute_bars("2026-11-19"), "old")
        days = ["2026-11-18", "2026-11-19", "2026-11-20"]
        todo, _ = backfill.plan(self.home, days, ["1m"], ["RELIANCE"], "kite", SAT_EVENING)
        with mock.patch.object(nc, "utc_now", return_value=SAT_EVENING):
            rec = backfill.backfill_bars(self.home, todo, "kite", SAT_EVENING)
        self.assertEqual((rec["written"], rec["replaced"], rec["failed"]), (3, 1, {}))
        from test_kite import SESSIONS
        for d in days:
            doc = self.read("1m", d, "RELIANCE")
            # the fake Kite's candles open at 1300 + the session's place in its list (and it serves only 09:15 on
            # most days); what matters here is that the file holds Kite's bars and says so
            want = 1300 + SESSIONS.index(datetime.date.fromisoformat(d))
            self.assertEqual((doc["source"], doc["bars"][0][1]), ("kite", want))
        self.assertTrue(os.path.exists(market.superseded_path(self.home, "1m", "2026-11-19", "RELIANCE", "yahoo")))


class Daily(Home):
    def file(self, day):
        d = datetime.date.fromisoformat(day).strftime("%d-%b-%Y")
        return ("SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, "
                "AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
                "INFY, EQ, %s, 99, 100.00, 101.00, 99.00, 100.5, 100.50, 100.2, 3600, 3.6, 50, 1800, 50.00\n"
                "INFY, BE, %s, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, -, -\n" % (d, d)).encode()

    def test_nse_files_are_kept_as_published_with_their_hash(self):
        calls = []

        def get(url):
            calls.append(url)
            if "19112026" in url:
                return 404, b""
            if "18112026" in url:
                return 200, self.file("2026-11-17")                     # the wrong day's file
            return 200, self.file(DAY)
        rec = backfill.backfill_daily(self.home, ["2026-11-18", "2026-11-19", DAY], SAT_EVENING, get=get,
                                      sleep=lambda s: None, kinds=("equities",))
        self.assertEqual((rec["written"], rec["not_published"]), (1, ["equities 2026-11-19"]))
        self.assertIn("equities 2026-11-18", rec["failed"])
        index = ac.read_json(os.path.join(self.home, "archive", "nse-daily", "index.json"))
        self.assertEqual(len(index[DAY]["sha256"]), 64)
        self.assertEqual(backfill.nse_daily(self.home, DAY)["INFY"]["high"], 101.0)
        rec = backfill.backfill_daily(self.home, [DAY], SAT_EVENING, get=get, sleep=lambda s: None,
                                      kinds=("equities",))
        self.assertEqual((rec["kept"], rec["requests"]), (1, 0))           # incremental


class Verify(Home):
    def put(self, iv, day, sym, bars, source="yahoo"):
        market.write_day(self.home, sym, iv, day, bars, "t", source)

    def test_a_clean_archive_passes(self):
        b1 = minute_bars(DAY, end="15:15")
        self.put("1m", DAY, "INFY", b1)
        self.put("5m", DAY, "INFY", five_from(b1))
        v = backfill.verify(self.home)
        self.assertTrue(v["ok"])
        self.assertEqual(v["intervals"]["1m"]["missing_only_from_1515"], 1)
        self.assertEqual(v["agg_1m_vs_5m"]["mismatched"], 0)

    def test_it_finds_disagreements(self):
        b1 = minute_bars(DAY, end="15:15")
        b5 = five_from(b1)
        b5[3][2] += 5                                                    # a 5m high the 1m bars never reached
        self.put("1m", DAY, "INFY", b1)
        self.put("5m", DAY, "INFY", b5)
        self.put("1m", DAY, "TCS", minute_bars(DAY, end="15:15", base=200), "kite")
        path = market.archive_path(self.home, "1m", DAY, "INFY")
        doc = market.read_day(path)
        doc["date"] = "2026-11-19"
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.makedirs(os.path.join(self.home, "archive", "nse-daily"))
        with gzip.open(os.path.join(self.home, "archive", "nse-daily", DAY + ".csv.gz"), "wb") as fh:
            fh.write(Daily.file(self, DAY).replace(b"101.00", b"100.20"))   # NSE's high below the bars' high
        v = backfill.verify(self.home)
        self.assertFalse(v["ok"])
        self.assertEqual(v["agg_1m_vs_5m"]["mismatched"], 1)
        self.assertEqual(len(v["meta_mismatch"]), 1)
        self.assertEqual(v["vs_nse"]["outside_day_range"], 1)
        self.assertEqual([x["day"] for x in v["mixed_source_days"]], [DAY])
        self.assertIn("PROBLEMS", backfill.summary(v))


if __name__ == "__main__":
    unittest.main()
