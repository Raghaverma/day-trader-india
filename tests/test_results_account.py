"""The results account (results_account.py): NSE's files and lists as the recorder saves them, the tested rules, fills
only at an open that came after the decision, splits and dividends on what it holds, and mails that never break."""

import csv
import datetime
import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from _load import ROOT

sys.path.insert(0, os.path.join(ROOT, "autopilot"))
import autopilot_common as ac  # noqa: E402
import progress  # noqa: E402
import record  # noqa: E402
import results_account as ra  # noqa: E402
import run_day  # noqa: E402

nc = ac.nc
CFG = {"broker": "paper", "autopilot": True}
SET = {"results_account": {"enabled": True, "cash": 1000000, "mail": True}}
HEAD = ["SYMBOL", " SERIES", " DATE1", " PREV_CLOSE", " OPEN_PRICE", " HIGH_PRICE", " LOW_PRICE", " LAST_PRICE",
        " CLOSE_PRICE", " AVG_PRICE", " TTL_TRD_QNTY", " TURNOVER_LACS", " NO_OF_TRADES", " DELIV_QTY", " DELIV_PER"]


def utc(ist_text):
    return datetime.datetime.strptime(ist_text, "%Y-%m-%d %H:%M") - datetime.timedelta(hours=5, minutes=30)


def evening(day, at="19:05"):
    return utc("%s %s" % (day, at))


def sessions(first, n):
    out, d = [], datetime.date.fromisoformat(first)
    while len(out) < n:
        if nc.trading_day(d)[0]:
            out.append(d.isoformat())
        d += datetime.timedelta(days=1)
    return out


DAYS = sessions("2026-08-03", 140)
E1 = 70                                   # the results day used by most tests; the decision is on E1 + 1


class Market(object):
    """A small made-up NSE: every share trades at its price with 1,000 lakh a day unless a test says otherwise, saved
    the way the recorder saves it."""

    def __init__(self, shares=("AAA", "BBB", "CCC"), days=DAYS, price=100.0):
        self.home = tempfile.mkdtemp()
        self.days, self.shares = days, list(shares) + [ra.INDEX]
        self.price = {s: price for s in self.shares}
        self.bars, self.series, self.gone, self.born = {}, {}, {}, {}
        self.meetings, self.actions = [], []
        self.names = {ra.INDEX: "NIPPON INDIA ETF NIFTY 50 BEES"}
        ac.write_json(os.path.join(self.home, "config.json"), CFG)

    def close(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def bar(self, sym, i, open_=None, close=None, vol=1.0, high=None, low=None):
        """From day i on `sym` costs `close`; on day i it opens at `open_` and trades `vol` times the usual shares."""
        self.bars[(sym, i)] = (open_, close, vol, high, low)

    def results(self, sym, day, purpose="Financial Results", desc=""):
        self.meetings.append({"bm_symbol": sym, "bm_date": self.dmy(day), "bm_purpose": purpose, "bm_desc": desc,
                              "sm_name": "%s Industries Limited" % sym.title()})

    def action(self, sym, day, subject, face="10"):
        self.actions.append({"symbol": sym, "series": "EQ", "exDate": self.dmy(day), "subject": subject,
                             "faceVal": face})

    @staticmethod
    def dmy(day):
        return datetime.date.fromisoformat(day).strftime("%d-%b-%Y")

    def put(self, name, key, data, url="https://www.nseindia.com/x"):
        path = record.file_of(self.home, name, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with gzip.open(path, "wb") as fh:
            fh.write(data)
        idx = record.load_index(self.home, name)
        idx[key] = {"url": url, "sha256": "x"}
        ac.write_json(os.path.join(os.path.dirname(path), "index.json"), idx)

    def write(self, upto=None):
        """The daily files (all, or up to a day) and one list of meetings and of actions covering every date."""
        price, last = dict(self.price), {}
        for i, day in enumerate(self.days):
            if upto is not None and i > upto:
                break
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(HEAD)
            for s in self.shares:
                if i < self.born.get(s, 0) or i >= self.gone.get(s, 10 ** 6):
                    continue
                before = last.get(s, price[s])
                o, c, vol, hi, lo = self.bars.get((s, i), (None, None, 1.0, None, None))
                c = price[s] if c is None else c
                o = (before if (s, i) not in self.bars else c) if o is None else o
                hi, lo = max(o, c) if hi is None else hi, min(o, c) if lo is None else lo
                if (s, i) not in self.bars:
                    hi, lo = hi + 0.5, lo - 0.5
                qty = vol * 1e8 / c
                w.writerow([s] + [" %s" % x for x in (self.series.get((s, i), "EQ"), self.dmy(day), "%.2f" % before,
                                                      o, hi, lo, c, c, c, int(qty), "%.2f" % (qty * c / 1e5), 10,
                                                      "-", "-")])
                price[s] = last[s] = c
            self.put("bhavcopy", day, buf.getvalue().encode())
        rng = "https://www.nseindia.com/api/x?index=equities&from_date=01-07-2026&to_date=31-12-2027"
        self.put("board_meetings", self.days[0], json.dumps(self.meetings).encode(), rng)
        self.put("corp_actions", self.days[0], json.dumps(self.actions).encode(), rng)
        names = [["Symbol", "Series", "Security Name", "Band", "Remarks"]]
        names += [[s, "EQ", self.names.get(s, "%s INDUSTRIES LIMITED" % s), "20", "-"] for s in self.shares]
        self.put("sec_list", self.days[0], "\n".join(",".join(r) for r in names).encode())
        return self

    def strong(self, sym, i, rise=0.10, volume=3.0):
        """Good results on day i: the share jumps `rise` that day on `volume` times its usual shares."""
        self.results(sym, self.days[i])
        self.bar(sym, i, close=round(self.price[sym] * (1 + rise), 2), vol=volume)

    def evenings(self, first, last, cfg=CFG, settings=SET, at="23:05"):
        """Run the account on each evening from day `first` to day `last`; returns the mails."""
        mails = []
        for i in range(first, last + 1):
            ra.run(self.home, settings, cfg, evening(self.days[i], at), show=lambda x: None,
                   sender=lambda s, t: (mails.append((s, t)) or True, "sent"))
        return mails

    def state(self):
        return ra.load_state(self.home)

    def day(self, i):
        return ac.read_json(os.path.join(ra.home_of(self.home), "days", "%s.json" % self.days[i]))


class Base(unittest.TestCase):
    def market(self, *a, **k):
        m = Market(*a, **k)
        self.addCleanup(m.close)
        return m


class NseFiles(Base):
    def test_actions_are_read_as_nse_writes_them(self):
        f = ra.read_action
        self.assertEqual(f("Bonus 1:1")["split"], 0.5)
        self.assertAlmostEqual(f("Bonus 2:1")["split"], 1 / 3.0)
        self.assertEqual(f("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share")["split"],
                         0.1)
        self.assertEqual(f("Interim Dividend - Rs 8.50 Per Share")["dividend"], 8.5)
        self.assertEqual(f("Interim Dividend - Rs 8 Per Share/Special Dividend - Rs 1,005.50 Per Share")["dividend"],
                         1013.5)
        self.assertEqual(f("Annual General Meeting/Dividend 50%", 10)["dividend"], 5.0)
        self.assertEqual(f("Rights 1:5 @ Premium Rs 1,190/-", 10)["rights"], (1.0, 5.0, 1200.0))
        self.assertTrue(f("Demerger")["demerger"])
        for quiet in ("Annual General Meeting", "Bonus NCRPS 4:1", "Bonus Debentures 1:1", "Buyback", ""):
            a = f(quiet)
            self.assertEqual((a["split"], a["rights"], a["demerger"], a["dividend"]), (1.0, None, False, 0.0), quiet)

    def test_a_daily_file_keeps_shares_and_skips_blank_prices(self):
        m = self.market(["AAA", "BND", "BLANK"], days=DAYS[:2])
        m.series[("BND", 0)] = "GS"
        m.write()
        path = record.file_of(m.home, "bhavcopy", DAYS[0])
        with gzip.open(path, "rt") as fh:
            text = fh.read().replace("BLANK, EQ, %s, 100.00, 100.0" % m.dmy(DAYS[0]),
                                     "BLANK, EQ, %s, 100.00, -" % m.dmy(DAYS[0]))
        with gzip.open(path, "wt") as fh:
            fh.write(text)
        rows = ra.read_day(path)
        self.assertEqual(sorted(rows), ["AAA", ra.INDEX])
        self.assertEqual((rows["AAA"].open, rows["AAA"].series, rows["AAA"].value), (100.0, "EQ", 1000.0))

    def test_a_file_that_is_not_nses_is_refused(self):
        m = self.market(days=DAYS[:1])
        m.put("bhavcopy", DAYS[0], b"<html>try later</html>")
        with self.assertRaises(ra.ResultsError):
            ra.read_day(record.file_of(m.home, "bhavcopy", DAYS[0]))

    def test_a_moved_meeting_counts_once_on_its_new_date(self):
        m = self.market()
        api = "https://www.nseindia.com/api/x?index=equities&from_date=%s&to_date=%s"
        old = [{"bm_symbol": "AAA", "bm_date": "10-Nov-2026", "bm_purpose": "Financial Results"}]
        new = [{"bm_symbol": "AAA", "bm_date": "12-Nov-2026", "bm_purpose": "Board Meeting Intimation",
                "bm_desc": "x" * 200 + " approve the audited financial Results"},
               {"bm_symbol": "BBB", "bm_date": "12-Nov-2026", "bm_purpose": "Fund Raising", "bm_desc": ""}]
        m.put("board_meetings", "2026-11-05", json.dumps(old).encode(), api % ("06-11-2026", "04-01-2027"))
        m.put("board_meetings", "2026-11-06", json.dumps(new).encode(), api % ("07-11-2026", "05-01-2027"))
        a, b = datetime.date(2026, 11, 6), datetime.date(2026, 11, 13)
        found, missing = ra.results_meetings(m.home, a, b)
        self.assertEqual({s: x["date"] for s, x in found.items()}, {"AAA": "2026-11-12"})
        self.assertEqual(missing, [])
        self.assertEqual(ra.results_meetings(m.home, datetime.date(2026, 11, 4), a)[1],
                         [datetime.date(2026, 11, 4), datetime.date(2026, 11, 5)])


class Rules(Base):
    def test_rank_counts_missing_days_as_nothing_and_leaves_out_funds_and_restricted_shares(self):
        m = self.market(["BIG", "HALF", "FUND", "HELD", "SMALL"], days=DAYS[:80])
        for i in range(80):
            m.bar("BIG", i, vol=5.0)
            m.bar("FUND", i, vol=50.0)
        m.names["FUND"] = "SOME MUTUAL FUND SILVER ETF"
        m.born["HALF"] = 45                                      # 35 of 80 days: its median day is nothing
        m.series[("HELD", 79)] = "BE"
        px = ra.load_prices(m.write().home, DAYS[79])
        self.assertEqual(px.rank(79), {"BIG": 1, "SMALL": 2})
        self.assertIn("HELD", px.rank(78))

    def test_a_strong_result_is_measured_from_the_close_before_the_meeting(self):
        m = self.market()
        m.strong("AAA", E1, rise=0.10, volume=3.0)
        m.bar("AAA", E1 + 1, close=112.0)
        m.bar(ra.INDEX, E1 + 1, close=101.0)
        x = ra.load_prices(m.write().home, DAYS[E1 + 1]).reaction("AAA", E1 + 1)
        self.assertAlmostEqual(x["rise"], 0.12)
        self.assertAlmostEqual(x["beat"], 0.11)
        self.assertAlmostEqual(x["volume_x"], 3.0 * 100 / 110, places=2)      # in shares, as NSE counts it
        self.assertEqual(x["doubts"], [])

    def test_a_split_inside_the_window_is_not_a_fall(self):
        m = self.market()
        m.strong("AAA", E1, rise=0.10, volume=3.0)
        m.action("AAA", DAYS[E1 + 1], "Bonus 1:1")
        m.bar("AAA", E1 + 1, open_=55.0, close=56.0)
        x = ra.load_prices(m.write().home, DAYS[E1 + 1]).reaction("AAA", E1 + 1)
        self.assertAlmostEqual(x["rise"], 0.12)
        self.assertAlmostEqual(x["volume_x"], 3.0 * 100 / 110, places=2)
        self.assertEqual(x["doubts"], [])

    def test_too_little_history_gives_no_answer(self):
        m = self.market()
        m.born["AAA"] = E1 - 10
        m.strong("AAA", E1)
        self.assertIsNone(ra.load_prices(m.write().home, DAYS[E1 + 1]).reaction("AAA", E1 + 1))

    def test_what_is_bought_and_what_is_not(self):
        m = self.market(["AAA", "BBB", "LOWVOL", "WEAK", "CHEAP", "QUIET", "NEWS"])
        m.strong("AAA", E1, rise=0.08)
        m.strong("BBB", E1, rise=0.15)
        m.strong("LOWVOL", E1, rise=0.10, volume=1.5)
        m.strong("WEAK", E1, rise=0.04)
        m.price["CHEAP"] = 15.0
        m.strong("CHEAP", E1)
        m.bar("NEWS", E1, close=112.0, vol=5.0)                   # a jump with no results
        m.write().evenings(E1 + 1, E1 + 1)
        rec = m.day(E1 + 1)
        self.assertEqual([s["symbol"] for s in rec["seen"]], ["BBB", "CHEAP", "LOWVOL", "AAA", "WEAK"])
        self.assertEqual([s["symbol"] for s in rec["seen"] if s["strong"]], ["BBB", "AAA"])
        self.assertEqual([(o["side"], o["symbol"], o["qty"]) for o in m.state()["orders"]],
                         [("buy", "BBB", 434), ("buy", "AAA", 462)])          # the strongest first, 50,000 each
        self.assertEqual(rec["seen"][0]["name"], "Bbb Industries Limited")

    def test_results_on_a_weekend_count_from_the_next_session(self):
        m = self.market()
        i = next(k for k in range(E1, 100) if datetime.date.fromisoformat(DAYS[k]).weekday() == 0)     # a Monday
        saturday = (datetime.date.fromisoformat(DAYS[i]) - datetime.timedelta(days=2)).isoformat()
        m.results("AAA", saturday)
        m.bar("AAA", i, close=110.0, vol=3.0)
        m.write().evenings(i, i + 1)
        self.assertEqual(m.day(i)["seen"], [])
        self.assertEqual([o["symbol"] for o in m.state()["orders"]], ["AAA"])

    def test_the_most_traded_300_only(self):
        with mock.patch.object(ra, "UNIVERSE", 2):
            m = self.market(["AAA", "BBB", "CCC"])
            for i in range(E1 + 2):
                m.bar("BBB", i, vol=3.0)
                m.bar("CCC", i, vol=2.0)
            m.strong("AAA", E1)
            m.write().evenings(E1 + 1, E1 + 1)
            self.assertEqual((m.day(E1 + 1)["seen"], m.state()["orders"]), ([], []))

    def test_no_orders_before_60_saved_sessions(self):
        m = self.market()
        m.strong("AAA", 30)
        m.write().evenings(31, 31)
        self.assertEqual(m.state()["orders"], [])
        self.assertIn("60 saved sessions", m.day(31)["notes"][0])

    def test_charges_on_a_delivery_order(self):
        self.assertEqual(ra.charges("buy", 100, 1000), 118.74)         # STT 100, stamp 15, fees 3.17, GST 0.57
        self.assertEqual(ra.charges("sell", 100, 1000), 119.08)        # STT 100, fees 3.17, GST 0.57, DP 15.34


class Trading(Base):
    def test_bought_at_the_next_open_and_sold_60_trading_days_later(self):
        m = self.market()
        m.strong("AAA", E1)
        m.bar("AAA", E1 + 2, open_=111.0, close=115.0)
        m.bar("AAA", E1 + 62, open_=130.0, close=131.0)
        m.bar(ra.INDEX, E1 + 30, close=105.0)
        m.write()
        mails = m.evenings(E1 + 1, E1 + 1)
        o = m.state()["orders"][0]
        self.assertEqual((o["qty"], o["decided_at"]), (454, nc.utc_iso(evening(DAYS[E1 + 1], "23:05"))))
        self.assertIn("1 to buy", mails[0][0])
        mails = m.evenings(E1 + 2, E1 + 2)
        st = m.state()
        p = st["positions"][0]
        cost = round(454 * 111.17 + ra.charges("buy", 454, 111.17), 2)
        self.assertEqual((p["price"], p["cost"], p["bought"]), (111.17, cost, DAYS[E1 + 2]))   # 111 plus 0.15%
        self.assertAlmostEqual(st["cash"], 1000000 - cost, places=2)
        self.assertAlmostEqual(st["value"], 1000000 - cost + 454 * 115, places=2)
        self.assertIn("bought 1", mails[0][0])
        mails = m.evenings(E1 + 3, E1 + 60)
        self.assertEqual((len(m.state()["positions"]), m.state()["orders"], mails), (1, [], []))
        m.evenings(E1 + 61, E1 + 61)
        self.assertEqual([(o["side"], o["symbol"]) for o in m.state()["orders"]], [("sell", "AAA")])
        mails = m.evenings(E1 + 62, E1 + 62)
        st = m.state()
        t = st["closed"][0]
        got = round(454 * 129.81 - ra.charges("sell", 454, 129.81), 2)                         # 130 less 0.15%
        self.assertEqual((t["sold"], t["sessions"], t["sell_price"]), (DAYS[E1 + 62], 60, 129.81))
        self.assertAlmostEqual(t["net"], got - cost, places=2)
        self.assertEqual(t["nifty_pct"], 5.0)
        self.assertEqual((st["positions"], st["orders"]), ([], []))
        self.assertAlmostEqual(st["cash"], 1000000 - cost + got, places=2)
        self.assertEqual(st["value"], st["cash"])
        self.assertIn("SOLD TODAY", mails[0][1])
        self.assertIn("held 60 trading days", mails[0][1])

    def test_nothing_fills_at_an_open_that_had_passed_when_it_was_decided(self):
        m = self.market()
        m.strong("AAA", E1)
        m.bar("AAA", E1 + 2, open_=111.0, close=150.0)
        m.bar("AAA", E1 + 3, open_=152.0, close=152.0, high=153.0)
        m.write(upto=E1 + 1)
        noon = evening(DAYS[E1 + 2], "12:00")                    # the Mac was off the evening before
        ra.run(m.home, SET, CFG, noon, sender=lambda s, t: (True, ""), show=lambda x: None)
        self.assertEqual((m.state()["session"], len(m.state()["orders"])), (DAYS[E1 + 1], 1))
        m.write().evenings(E1 + 2, E1 + 2)
        self.assertEqual((m.state()["positions"], m.state()["orders"][0]["late"]), ([], 1))
        m.evenings(E1 + 3, E1 + 3)
        self.assertEqual(m.state()["positions"][0]["price"], round(152 * 1.0015, 2))

    def test_a_buy_that_missed_more_than_two_opens_is_dropped(self):
        m = self.market()
        m.strong("AAA", E1)
        m.write()
        m.evenings(E1, E1)
        late = evening(DAYS[E1 + 4], "23:05")                    # four evenings are caught up at once
        ra.run(m.home, SET, CFG, late, sender=lambda s, t: (True, ""), show=lambda x: None)
        st = m.state()
        self.assertEqual((st["session"], st["positions"], st["orders"]), (DAYS[E1 + 4], [], []))
        self.assertIn("missed 3 opens", m.day(E1 + 4)["dropped"][0]["why"])

    def test_several_sessions_caught_up_at_once_make_one_mail(self):
        m = self.market()
        m.strong("AAA", E1 - 1)
        m.strong("BBB", E1 + 1)
        m.write().evenings(E1, E1)
        mails = m.evenings(E1 + 3, E1 + 3)
        self.assertEqual(len(mails), 1)
        self.assertIn("1 to buy", mails[0][0])                           # BBB, decided only now
        self.assertIn("bought 1", mails[0][0])                           # AAA, decided before that open
        self.assertIn("BOUGHT SINCE %s" % ra.day_words(DAYS[E1 + 1]).upper(), mails[0][1])
        self.assertIsNone(m.state()["mail"])

    def test_a_share_locked_at_its_limit_does_not_fill(self):
        m = self.market()
        m.strong("AAA", E1)
        m.strong("BBB", E1)
        m.bar("AAA", E1 + 2, open_=132.0, close=132.0, vol=0.1)                 # one price all day, up
        m.bar("BBB", E1 + 62, open_=88.0, close=88.0, vol=0.1)                  # one price all day, down
        m.bar("BBB", E1 + 63, open_=90.0, close=91.0)
        m.write().evenings(E1 + 1, E1 + 62)
        self.assertIn("upper limit", m.day(E1 + 2)["dropped"][0]["why"])
        self.assertEqual([p["symbol"] for p in m.state()["positions"]], ["BBB"])
        self.assertIn("could not be sold", m.day(E1 + 62)["alerts"][0])
        m.evenings(E1 + 63, E1 + 63)
        self.assertEqual(m.state()["closed"][0]["sell_price"], round(90 * 0.9985, 2))

    def test_twenty_at_most_and_never_the_same_share_twice(self):
        names = ["S%02d" % k for k in range(23)]
        m = self.market(names)
        for k, s in enumerate(names):
            m.strong(s, E1, rise=0.10 + k / 1000.0)
        m.results("S22", DAYS[E1 + 5])
        m.bar("S22", E1 + 5, close=140.0, vol=5.0)
        m.write().evenings(E1 + 1, E1 + 6)
        st = m.state()
        self.assertEqual(len(st["positions"]), 20)
        self.assertEqual(sorted(p["symbol"] for p in st["positions"]), names[3:])             # the strongest 20
        self.assertEqual([s["decision"] for s in m.day(E1 + 1)["seen"][-3:]], ["no free slot"] * 3)
        self.assertEqual(m.day(E1 + 6)["seen"][0]["decision"], "already held")
        self.assertGreaterEqual(st["cash"], 0)

    def test_a_failed_sale_does_not_make_room_for_a_21st_company(self):
        names = ["S%02d" % k for k in range(21)]
        m = self.market(names)
        for s in names[:20]:
            m.strong(s, E1)
        m.strong("S20", E1 + 60)
        for s in names[:20]:
            m.bar(s, E1 + 62, open_=99.0, close=99.0, vol=0.1)                  # every sale is locked out
        m.write().evenings(E1 + 1, E1 + 62)
        self.assertEqual(len(m.state()["positions"]), 20)
        self.assertEqual(m.day(E1 + 62)["dropped"][0]["symbol"], "S20")
        self.assertIn("a sale did not go through", m.day(E1 + 62)["dropped"][0]["why"])

    def test_the_money_adds_up(self):
        names = ["S%02d" % k for k in range(6)]
        m = self.market(names)
        for k, s in enumerate(names):
            m.strong(s, E1 + k, rise=0.08 + k / 100.0)
            m.bar(s, E1 + 20 + k, open_=100.0 + 7 * k, close=95.0 + 9 * k, high=170.0, low=90.0)
        m.action("S01", DAYS[E1 + 30], "Bonus 1:2")
        px = 95.0 + 9
        m.bar("S01", E1 + 30, open_=round(px * 2 / 3, 2), close=round(px * 2 / 3, 2), high=80.0, low=60.0)
        m.action("S02", DAYS[E1 + 31], "Interim Dividend - Rs 3 Per Share")
        m.action("S03", DAYS[E1 + 32], "Rights 1:4 @ Premium Rs 40/-")
        m.write().evenings(E1 + 1, E1 + 65)
        st = m.state()
        self.assertEqual((len(st["closed"]), len(st["positions"])), (4, 2))
        made = sum(t["net"] for t in st["closed"])
        made += sum(p["qty"] * p["close"] + p["income"] - p["cost"] for p in st["positions"])
        self.assertAlmostEqual(st["value"], 1000000 + made, places=1)
        self.assertGreater(next(t for t in st["closed"] if t["symbol"] == "S03")["income"], 0)

    def test_a_share_dearer_than_a_slot_is_left_out(self):
        m = self.market()
        m.price["AAA"] = 60000.0
        m.strong("AAA", E1)
        m.write().evenings(E1 + 1, E1 + 1)
        self.assertEqual((m.state()["orders"], m.day(E1 + 1)["seen"][0]["decision"]),
                         ([], "one share costs more than a slot"))

    def test_a_buy_never_spends_more_than_the_cash(self):
        st = ra.new_account(50000)
        st.update(session=DAYS[0], n=5)
        m = self.market(days=DAYS[:3])
        m.bar("AAA", 1, open_=104.0, close=105.0)
        px = ra.load_prices(m.write().home, DAYS[2])
        order = {"side": "buy", "symbol": "AAA", "qty": 500, "slot": 50000.0, "signal": {},
                 "decided_at": nc.utc_iso(evening(DAYS[0]))}
        st["orders"] = [dict(order), dict(order, symbol="BBB")]
        rec = {"dropped": [], "bought": [], "sold": [], "alerts": []}
        ra.fill(st, px, 1, 100.0, rec)
        self.assertEqual([(p["symbol"], p["qty"]) for p in st["positions"]], [("AAA", 479)])
        self.assertGreaterEqual(st["cash"], 0)
        self.assertEqual(rec["dropped"][0]["why"], "not enough free cash")


class CorporateActions(Base):
    def held(self, m):
        m.strong("AAA", E1)
        return m

    def test_a_split_keeps_the_value_and_a_dividend_goes_to_cash(self):
        m = self.held(self.market())
        m.action("AAA", DAYS[E1 + 10], "Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share")
        m.bar("AAA", E1 + 10, open_=22.0, close=22.0, high=22.5)
        m.action("AAA", DAYS[E1 + 20], "Interim Dividend - Rs 1.50 Per Share")
        m.write().evenings(E1 + 1, E1 + 9)
        a = m.state()
        m.evenings(E1 + 10, E1 + 10)
        b = m.state()
        self.assertEqual((a["positions"][0]["qty"], b["positions"][0]["qty"]), (454, 2270))
        self.assertAlmostEqual(a["value"], b["value"], places=2)
        self.assertAlmostEqual(b["positions"][0]["price"], a["positions"][0]["price"] / 5)
        mails = m.evenings(E1 + 11, E1 + 20)
        c = m.state()
        self.assertAlmostEqual(c["cash"] - b["cash"], 2270 * 1.5, places=2)
        self.assertEqual(c["positions"][0]["income"], 3405.0)
        self.assertEqual(mails, [])                                   # a dividend alone is not worth a mail
        self.assertIn("paid ₹3,405 in dividends", m.day(E1 + 20)["notes"][0])

    def test_no_dividend_on_a_share_bought_on_the_ex_date(self):
        m = self.held(self.market())
        m.action("AAA", DAYS[E1 + 2], "Dividend - Rs 5 Per Share")
        m.write().evenings(E1 + 1, E1 + 2)
        self.assertEqual(m.state()["positions"][0]["income"], 0.0)

    def test_a_split_on_the_morning_of_the_buy_changes_its_size(self):
        m = self.held(self.market())
        m.action("AAA", DAYS[E1 + 2], "Bonus 1:1")
        m.bar("AAA", E1 + 2, open_=55.0, close=55.0, high=55.5)
        m.write().evenings(E1 + 1, E1 + 2)
        self.assertEqual(m.state()["positions"][0]["qty"], 908)

    def test_a_demerger_pays_what_the_price_lost(self):
        m = self.held(self.market())
        m.action("AAA", DAYS[E1 + 10], "Demerger")
        m.bar("AAA", E1 + 10, open_=77.0, close=77.0, high=78.0)
        m.write().evenings(E1 + 1, E1 + 9)
        before = m.state()["value"]
        m.evenings(E1 + 10, E1 + 10)
        self.assertAlmostEqual(m.state()["value"], before, places=0)
        self.assertIn("demerged business", m.day(E1 + 10)["alerts"][0])

    def test_what_the_price_does_not_show_is_not_applied_but_said(self):
        m = self.held(self.market())
        m.action("AAA", DAYS[E1 + 10], "Bonus 1:1")                      # listed, but the price does not halve
        m.bar("AAA", E1 + 15, open_=50.0, close=50.0, high=51.0)         # halves with nothing on the list
        m.write()
        m.evenings(E1 + 1, E1 + 9)
        mails = m.evenings(E1 + 10, E1 + 15)
        self.assertEqual(m.state()["positions"][0]["qty"], 454)
        self.assertIn("was not applied", m.day(E1 + 10)["alerts"][0])
        self.assertIn("nothing on NSE's list", m.day(E1 + 15)["alerts"][0])
        self.assertEqual(len(mails), 2)
        self.assertIn("worth a look", mails[0][0])

    def test_a_held_share_that_changes_its_symbol_is_followed(self):
        m = self.held(self.market(["AAA", "BBB", "AAANEW"]))
        m.gone["AAA"] = m.born["AAANEW"] = E1 + 8
        m.price["AAANEW"] = 110.0
        m.write().evenings(E1 + 1, E1 + 8)
        p = m.state()["positions"][0]
        self.assertEqual((p["symbol"], p["close"], p["missing"]), ("AAANEW", 110.0, 0))
        px = ra.load_prices(m.home, DAYS[E1 + 8])
        self.assertIn("AAANEW", px.rank(E1 + 8))                         # it keeps the old symbol's history
        m.evenings(E1 + 9, E1 + 62)
        self.assertEqual(m.state()["closed"][0]["symbol"], "AAANEW")

    def test_a_share_that_stops_trading_is_said_and_kept(self):
        m = self.held(self.market())
        m.gone["AAA"] = E1 + 8
        mails = m.write().evenings(E1 + 1, E1 + 63)
        st = m.state()
        self.assertEqual((len(st["positions"]), st["positions"][0]["close"]), (1, 110.0))
        self.assertIn("has not traded for 1 session;", m.day(E1 + 8)["alerts"][0])
        self.assertTrue(any("could not be sold (it did not trade)" in t for _s, t in mails))


class WhenItWorks(Base):
    def test_a_new_account_starts_at_the_latest_session_with_cash_only(self):
        m = self.market()
        m.write(upto=E1)
        m.evenings(E1, E1)
        st = m.state()
        self.assertEqual((st["session"], st["opened"], st["n"], st["value"]), (DAYS[E1], DAYS[E1], 1, 1000000.0))
        self.assertEqual(m.evenings(E1, E1), [])                                # and once a session is enough
        self.assertEqual(m.state()["n"], 1)

    def test_it_waits_for_the_evening_lists_until_2300(self):
        m = self.market()
        m.write(upto=E1)
        self.assertFalse(ra.ready(m.home, DAYS[E1], None, evening(DAYS[E1], "19:05")))
        self.assertTrue(ra.ready(m.home, DAYS[E1], None, evening(DAYS[E1], "23:00")))
        for name in ("board_meetings", "corp_actions", "sec_list"):
            m.put(name, DAYS[E1], b"[]" if name != "sec_list" else b"Symbol,Series,Security Name\n")
        self.assertTrue(ra.ready(m.home, DAYS[E1], DAYS[E1 - 1], evening(DAYS[E1], "19:05")))

    def test_it_waits_for_a_missing_session_then_goes_on_and_says_so(self):
        m = self.market()
        m.bar("AAA", E1 + 1, close=103.0)
        m.bar("BBB", E1 + 1, close=104.0)
        m.bar("CCC", E1 + 1, close=105.0)
        m.write(upto=E1 + 2)
        m.evenings(E1, E1)
        idx = record.load_index(m.home, "bhavcopy")
        idx.pop(DAYS[E1 + 1])
        ac.write_json(os.path.join(record.folder_of(m.home, "bhavcopy"), "index.json"), idx)
        for name in ("board_meetings", "corp_actions", "sec_list"):
            m.put(name, DAYS[E1 + 2], b"[]" if name != "sec_list" else b"Symbol,Series,Security Name\n")
        m.evenings(E1 + 2, E1 + 2, at="19:05")
        self.assertEqual(m.state()["session"], DAYS[E1])
        m.evenings(E1 + 2, E1 + 2, at="23:05")
        self.assertEqual(m.state()["session"], DAYS[E1 + 2])
        self.assertIn("no saved file", m.day(E1 + 2)["notes"][0])

    def test_off_or_not_paper_does_nothing(self):
        m = self.market()
        m.write(upto=E1)
        m.evenings(E1, E1, settings={})
        m.evenings(E1, E1, cfg=dict(CFG, broker="kite"))
        m.evenings(E1, E1, cfg=dict(CFG, autopilot=False))
        self.assertIsNone(m.state())
        self.assertFalse(ra.settings_of(ac.DEFAULTS)["enabled"])

    def test_it_writes_only_in_its_own_folder(self):
        m = self.market()
        m.strong("AAA", E1)
        m.write()

        def files():
            return {os.path.relpath(os.path.join(b, f), m.home): os.path.getmtime(os.path.join(b, f))
                    for b, _d, fs in os.walk(m.home) for f in fs}
        before = files()
        m.evenings(E1, E1 + 3)
        after = files()
        self.assertEqual({p: t for p, t in after.items() if p in before}, before)
        self.assertTrue(all(p.startswith(ra.DIR + os.sep) for p in set(after) - set(before)))

    def test_a_crash_is_kept_for_the_morning_mail_and_not_repeated_every_minute(self):
        m = self.market()
        m.write(upto=E1)
        ac.write_json(os.path.join(m.home, "autopilot.json"), SET)
        env = {"NSE_TRADER_HOME": m.home, "NSE_TEST_MODE": "1"}
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(ra, "work", side_effect=KeyError("boom")) as w:
                with self.assertRaises(KeyError):
                    ra.main(["--now", "%s 23:05" % DAYS[E1]])
                self.assertEqual(ra.main(["--now", "%s 23:06" % DAYS[E1]]), 0)
                self.assertEqual(w.call_count, 1)
            err = os.path.join(ra.home_of(m.home), "error.json")
            self.assertIn("boom", ac.read_json(err)["error"])
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(run_day.main(["results", "--now", "%s 23:20" % DAYS[E1]]), 0)
            self.assertFalse(os.path.exists(err))
            self.assertEqual(m.state()["session"], DAYS[E1])


class Words(Base):
    def test_a_failed_mail_is_tried_again_every_ten_minutes(self):
        m = self.market()
        m.strong("AAA", E1)
        m.write(upto=E1 + 1)
        calls = []

        def down(s, t):
            calls.append(s)
            return False, "no network"
        for at in ("23:05", "23:06", "23:15", "23:16", "23:25"):
            ra.run(m.home, SET, CFG, evening(DAYS[E1 + 1], at), sender=down, show=lambda x: None)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(m.evenings(E1 + 1, E1 + 1, at="23:40")), 1)
        self.assertEqual(m.evenings(E1 + 1, E1 + 1, at="23:55"), [])

    def test_the_mail_says_why(self):
        m = self.market()
        m.strong("AAA", E1)
        subject, text = m.write().evenings(E1 + 1, E1 + 1)[0]
        self.assertTrue(subject.startswith("[PAPER] Results account, "))
        self.assertIn("Buy AAA (Aaa Industries): 454 shares, about ₹49,940.", text)
        self.assertIn("rose 10.0%, 10.0 points more than the Nifty, on 2.7x its usual volume", text)
        self.assertIn("It holds no shares (20 at most) and ₹10,00,000 in cash.", text)
        self.assertNotIn("-0.0%", text)

    def test_the_morning_section(self):
        m = self.market()
        m.strong("AAA", E1)
        m.results("BBB", DAYS[E1 + 6])
        m.write(upto=E1 + 1)
        morning = evening(DAYS[E1 + 2], "08:42")
        self.assertIn("not started", ra.morning_lines(m.home, SET, CFG, morning)[1])
        m.evenings(E1 + 1, E1 + 1)
        lines = ra.morning_lines(m.home, SET, CFG, morning)
        self.assertFalse([x for x in lines if x.startswith("!!")])
        self.assertIn("At today's open:", " ".join(lines))
        self.assertIn("it was worth ₹10,00,000, what it started with.", lines[1])
        self.assertIn("Next results it will look at: BBB", lines[-1])
        m.write(upto=E1 + 2)
        lines = ra.morning_lines(m.home, SET, CFG, evening(DAYS[E1 + 3], "08:42"))
        self.assertIn("!! It has not worked on", lines[1])
        lines = ra.morning_lines(m.home, SET, CFG, evening(DAYS[E1 + 4], "08:42"))
        self.assertIn("!! It has not worked on", lines[1])
        m.evenings(E1 + 2, E1 + 2)
        lines = ra.morning_lines(m.home, SET, CFG, evening(DAYS[E1 + 4], "08:42"))
        self.assertIn("is not saved yet", lines[1])
        self.assertEqual(ra.morning_lines(m.home, {}, CFG, morning), [])

    def test_a_broken_account_never_breaks_the_morning_mail(self):
        with mock.patch.object(ra, "morning_lines", side_effect=RuntimeError("bad state")):
            self.assertEqual(progress.results_account_lines("/nowhere", SET, CFG, evening(DAYS[0])),
                             ["!! The results account could not be read: bad state"])

    def test_the_page_and_its_csv(self):
        m = self.market()
        m.strong("AAA", E1)
        m.strong("BBB", E1 + 20)
        folder = os.path.join(m.home, "journal-out")
        settings = dict(SET, journal={"enabled": True, "dir": folder, "pdf": False})
        m.write().evenings(E1 + 1, E1 + 62, settings=settings)
        with open(os.path.join(folder, "Results account", "Results account.md"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("| BBB |", text)
        self.assertIn("1 finished, 0 made money (0%)", text)
        self.assertIn("40 of 60", text)
        with open(os.path.join(folder, "Results account", "Trades.csv"), encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual([(r["symbol"], r["sessions"], r["beat_pts"]) for r in rows], [("AAA", "60", "10.0")])


if __name__ == "__main__":
    unittest.main()
