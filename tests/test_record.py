"""The NSE recorder (record.py): what is due when, the date checks that keep an old or wrong file out, retries and
give-ups, the request budget, the archive layout (backfill.py's for the end-of-day files) and the mail line."""

import datetime
import gzip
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
import record  # noqa: E402


def utc(ist_text):
    return datetime.datetime.strptime(ist_text, "%Y-%m-%d %H:%M") - datetime.timedelta(hours=5, minutes=30)


FRI, MON = datetime.date(2026, 12, 4), datetime.date(2026, 12, 7)


def bhav(d):
    return ("SYMBOL, SERIES, DATE1, PREV_CLOSE\nRELIANCE, EQ, %s, 1335.70\n" % d.strftime("%d-%b-%Y")).encode()


def index_close(d):
    return ("Index Name,Index Date,Open Index Value\nNifty 50,%s,26000\n" % d.strftime("%d-%m-%Y")).encode()


def deals(d):
    return ("Date,Symbol,Security Name,Client Name,Buy/Sell,Quantity Traded,Trade Price\n"
            "%s,CORONA,CORONA Remedies Limited,HDFC MUTUAL FUND,BUY,1155926,2216.50\n"
            % d.strftime("%d-%b-%Y").upper()).encode()


def fiidii(d):
    return json.dumps([{"category": "DII", "date": d.strftime("%d-%b-%Y"), "netValue": "743.19"},
                       {"category": "FII/FPI", "date": d.strftime("%d-%b-%Y"), "netValue": "-12.0"}]).encode()


def ban(trade):
    return ("Securities in Ban For Trade Date %s:\n1,AMBUJACEM\n" % trade.strftime("%d-%b-%Y").upper()).encode()


def preopen(d, hm="09:09:49"):
    return json.dumps({"timestamp": "%s %s" % (d.strftime("%d-%b-%Y"), hm),
                       "data": [{"metadata": {"symbol": "RELIANCE", "iep": 1335.5}}]}).encode()


class FakeNSE(object):
    """Answers by URL piece; anything not set is a 404."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []
        self.requests = 0

    def get(self, url):
        self.requests += 1
        self.calls.append(url)
        for piece, ans in self.answers.items():
            if piece in url:
                return ans(url) if callable(ans) else ans
        return 404, b""


def evening(session, next_session):
    return {"sec_bhavdata_full_%s" % session.strftime("%d%m%Y"): (200, bhav(session)),
            "ind_close_all_%s" % session.strftime("%d%m%Y"): (200, index_close(session)),
            "bulk.csv": (200, deals(session)), "block.csv": (200, deals(session)),
            "fiidiiTradeReact": (200, fiidii(session)), "fo_secban.csv": (200, ban(next_session)),
            "sec_list.csv": (200, b"Symbol,Series,Security Name,Band,Remarks\nX,BE,X LTD,2,-\n"),
            "reportASM": (200, b'{"longterm": {"data": []}, "shortterm": {"data": []}}'),
            "reportGSM": (200, b"[]"), "event-calendar": (200, b"[]"), "corporate-board-meetings": (200, b"[]"),
            "corporates-corporateActions": (200, b"[]")}


class Recorder(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        p = mock.patch.dict(os.environ, {"NSE_TEST_MODE": "1", "NSE_TRADER_HOME": self.home})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.home)
        self.settings = ac.load_settings(self.home)
        # only what a test is about: no catch-up of past sessions or announcement days unless it sets them
        self.settings["record"] = {"catchup_sessions": 1, "catchup_days": 0, "max_requests": 50}
        self.cfg = {"broker": "paper", "autopilot": True}
        self.said = []

    def run_at(self, ist, fake, **rs):
        s = json.loads(json.dumps(self.settings))
        s["record"].update(rs)
        record.run(self.home, s, self.cfg, utc(ist), fetcher=fake, show=self.said.append)
        return ac.read_json(os.path.join(self.home, "state", "record.json"))

    def saved(self, name, d):
        return record.saved(self.home, name, d.isoformat())

    # ------------------------------------------------------------ the pre-open book

    def test_preopen_saved_after_0909_with_todays_final_book(self):
        fake = FakeNSE({"market-data-pre-open": (200, preopen(MON))})
        self.run_at("2026-12-07 09:10", fake, catchup_sessions=0)
        self.assertTrue(self.saved("preopen", MON))
        idx = record.load_index(self.home, "preopen")[MON.isoformat()]
        self.assertEqual(idx["as_of"], "2026-12-07")
        with gzip.open(record.file_of(self.home, "preopen", MON.isoformat())) as fh:
            self.assertEqual(json.load(fh)["timestamp"], "07-Dec-2026 09:09:49")

    def test_preopen_before_0909_is_the_last_sessions_book(self):
        fake = FakeNSE({"market-data-pre-open": (200, preopen(FRI))})
        self.run_at("2026-12-07 08:30", fake)
        self.assertTrue(self.saved("preopen", FRI))
        self.assertFalse(self.saved("preopen", MON))

    def test_an_old_or_moving_book_waits_and_is_retried_every_2_minutes(self):
        fake = FakeNSE({"market-data-pre-open": (200, preopen(FRI))})
        st = self.run_at("2026-12-07 09:10", fake)
        self.assertFalse(self.saved("preopen", MON))
        self.assertEqual(st["attempts"]["preopen 2026-12-07"]["status"], "not_yet")
        n = len(fake.calls)
        self.run_at("2026-12-07 09:11", fake)              # too soon: not asked again
        self.assertEqual(len(fake.calls), n)
        fake.answers["market-data-pre-open"] = (200, preopen(MON, "09:05:10"))   # today, still moving
        self.run_at("2026-12-07 09:12", fake)
        self.assertFalse(self.saved("preopen", MON))
        fake.answers["market-data-pre-open"] = (200, preopen(MON))
        st = self.run_at("2026-12-07 09:14", fake)
        self.assertTrue(self.saved("preopen", MON))
        self.assertNotIn("preopen 2026-12-07", st["attempts"])

    def test_a_book_nse_has_already_replaced_is_missed_for_good(self):
        fake = FakeNSE({"market-data-pre-open": (200, preopen(MON))})
        st = self.run_at("2026-12-07 08:59", fake)          # wants Friday's; NSE already shows Monday's
        a = st["attempts"]["preopen 2026-12-04"]
        self.assertTrue(a["gone"])
        n = len(fake.calls)
        self.run_at("2026-12-07 09:05", fake)
        self.assertEqual([c for c in fake.calls[n:] if "pre-open" in c], [])
        self.assertIn("preopen 2026-12-04", st["summary"]["given_up"])

    # ------------------------------------------------------------ the evening files

    def test_evening_saves_every_session_file_for_today(self):
        fake = FakeNSE(evening(MON, datetime.date(2026, 12, 8)))
        fake.answers["market-data-pre-open"] = (200, preopen(MON))
        st = self.run_at("2026-12-07 19:05", fake)
        for name in record.SESSION_ITEMS:
            self.assertTrue(self.saved(name, MON), name)
        self.assertEqual(st["summary"]["session"], "2026-12-07")
        self.assertEqual(st["summary"]["session_missing"], [])
        self.assertEqual(record.load_index(self.home, "fo_ban")["2026-12-07"]["as_of"], "2026-12-08")

    def test_before_the_evening_it_is_still_the_last_sessions_files(self):
        fake = FakeNSE(evening(FRI, MON))
        self.run_at("2026-12-07 18:30", fake)
        self.assertTrue(self.saved("fiidii", FRI))
        self.assertFalse(self.saved("fiidii", MON))

    def test_files_nse_has_not_updated_yet_are_not_kept(self):
        tue = datetime.date(2026, 12, 8)
        fake = FakeNSE(evening(MON, tue))
        for k in ("bulk.csv", "block.csv"):
            fake.answers[k] = (200, deals(FRI))
        fake.answers["fiidiiTradeReact"] = (200, fiidii(FRI))
        fake.answers["fo_secban.csv"] = (200, ban(MON))      # still the list for today, not tomorrow's
        fake.answers["market-data-pre-open"] = (200, preopen(MON))
        st = self.run_at("2026-12-07 19:01", fake)
        for name in ("bulk", "block", "fiidii", "fo_ban"):
            self.assertFalse(self.saved(name, MON), name)
            self.assertEqual(st["attempts"]["%s 2026-12-07" % name]["status"], "not_yet")
        self.assertEqual(sorted(st["summary"]["session_missing"]), ["block", "bulk", "fiidii", "fo_ban"])
        self.assertEqual([x for x in self.said if not x.startswith("saved")], [])   # waiting is not worth a log line
        self.run_at("2026-12-07 19:20", fake)                 # inside retry_min: nothing asked
        fake.answers.update(evening(MON, tue))
        st = self.run_at("2026-12-07 19:32", fake)
        self.assertEqual(st["summary"]["session_missing"], [])

    def test_retries_stop_after_max_attempts(self):
        fake = FakeNSE(evening(MON, datetime.date(2026, 12, 8)))
        fake.answers["fiidiiTradeReact"] = (200, fiidii(FRI))
        t = utc("2026-12-07 19:00")
        for i in range(5):
            s = json.loads(json.dumps(self.settings))
            s["record"].update(max_attempts=3, retry_min=30)
            record.run(self.home, s, self.cfg, t + datetime.timedelta(minutes=31 * i), fetcher=fake,
                       show=self.said.append)
        asked = [c for c in fake.calls if "fiidii" in c]
        self.assertEqual(len(asked), 3)
        self.assertTrue(any("attempt 3" in x for x in self.said))

    def test_an_error_page_is_never_kept(self):
        fake = FakeNSE(evening(MON, datetime.date(2026, 12, 8)))
        fake.answers["sec_bhavdata_full_07122026"] = (200, b"<html>Access denied</html>")
        fake.answers["market-data-pre-open"] = (200, preopen(MON))
        fake.answers["reportGSM"] = (403, b"")
        fake.answers["reportASM"] = (200, b"<html>")
        st = self.run_at("2026-12-07 19:05", fake)
        for name in ("bhavcopy", "gsm", "asm"):
            self.assertFalse(self.saved(name, MON), name)
            self.assertEqual(st["attempts"]["%s 2026-12-07" % name]["status"], "bad")
        self.assertEqual(len([x for x in self.said if not x.startswith("saved")]), 3)

    # ------------------------------------------------------------ the end-of-day files, backfill.py's layout

    def test_missing_end_of_day_files_are_fetched_again_in_backfill_layout(self):
        fake = FakeNSE({"_04122026": lambda u: (200, bhav(FRI) if "bhav" in u else index_close(FRI)),
                        "_03122026": (404, b"")})
        self.run_at("2026-12-07 08:00", fake, catchup_sessions=2)
        self.assertTrue(self.saved("bhavcopy", FRI))
        self.assertTrue(os.path.exists(os.path.join(self.home, "archive", "nse-daily", "2026-12-04.csv.gz")))
        rec = record.load_index(self.home, "bhavcopy")["2026-12-04"]
        self.assertEqual(sorted(rec), ["bytes", "fetched_at", "sha256", "source", "url"])
        self.assertFalse(self.saved("bhavcopy", datetime.date(2026, 12, 3)))
        st = ac.read_json(os.path.join(self.home, "state", "record.json"))
        self.assertEqual(st["attempts"]["bhavcopy 2026-12-03"]["status"], "not_yet")

    def test_a_file_already_kept_is_not_asked_for_again(self):
        fake = FakeNSE(evening(FRI, MON))
        fake.answers["market-data-pre-open"] = (200, preopen(FRI))
        self.run_at("2026-12-06 23:00", fake)
        n = len(fake.calls)
        self.run_at("2026-12-07 00:30", fake)
        self.assertEqual(len(fake.calls), n)

    def test_the_request_budget_spreads_the_work_over_minutes(self):
        fake = FakeNSE(evening(FRI, MON))
        fake.answers["market-data-pre-open"] = (200, preopen(FRI))
        self.run_at("2026-12-06 23:00", fake, max_requests=4)
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(fake.calls[0].split("?")[0], record.API + "market-data-pre-open")   # most urgent first

    # ------------------------------------------------------------ announcements

    def test_announcements_for_a_day_once_it_is_over(self):
        fake = FakeNSE({"corporate-announcements": (200, b'[{"symbol": "TCS", "an_dt": "05-Dec-2026 10:00:00"}]')})
        self.run_at("2026-12-07 00:30", fake, catchup_days=1, catchup_sessions=0)
        self.assertTrue(self.saved("announcements", datetime.date(2026, 12, 5)))   # before 01:00: the day before last
        self.run_at("2026-12-07 01:05", fake, catchup_days=1, catchup_sessions=0)
        self.assertTrue(self.saved("announcements", datetime.date(2026, 12, 6)))
        self.assertIn("from_date=06-12-2026&to_date=06-12-2026", fake.calls[-1])
        self.assertFalse(self.saved("announcements", MON))

    def test_backfill_announcements(self):
        fake = FakeNSE({"from_date=02-12-2026": (500, b""), "corporate-announcements": (200, b"[]")})
        code = record.backfill_announcements(self.home, datetime.date(2026, 12, 1), datetime.date(2026, 12, 3),
                                             utc("2026-12-07 23:00"), fetcher=fake, show=self.said.append)
        self.assertEqual(code, 1)
        self.assertTrue(self.saved("announcements", datetime.date(2026, 12, 1)))
        self.assertFalse(self.saved("announcements", datetime.date(2026, 12, 2)))
        self.assertIn("2 days fetched, 1 failed", self.said[0])

    # ------------------------------------------------------------ off, and the mail line

    def test_off_does_nothing(self):
        fake = FakeNSE(evening(FRI, MON))
        self.run_at("2026-12-06 23:00", fake, enabled=False)
        self.assertEqual(fake.calls, [])

    def test_mail_line(self):
        self.assertIsNone(record.mail_line(None, utc("2026-12-07 08:42")))
        fake = FakeNSE(evening(FRI, MON))
        fake.answers["market-data-pre-open"] = (200, preopen(FRI))
        fake.answers["fiidiiTradeReact"] = (500, b"")
        st = self.run_at("2026-12-07 08:00", fake)
        line = record.mail_line(st, utc("2026-12-07 08:42"))
        self.assertIn("Fri 04 Dec: 11 of 12 files saved, missing fiidii", line)
        self.assertIn("pre-open book for Fri 04 Dec saved 08:00 IST", line)
        self.assertFalse(line.startswith("!!"))
        late = record.mail_line(st, utc("2026-12-07 12:00"))
        self.assertTrue(late.startswith("!! The NSE recorder last ran 07 Dec 08:00 IST, 4 hours ago"))

    def test_the_morning_mail_carries_the_line_and_never_fails_over_it(self):
        import progress
        fake = FakeNSE(evening(FRI, MON))
        fake.answers["market-data-pre-open"] = (200, preopen(FRI))
        st = self.run_at("2026-12-07 08:00", fake)
        line = progress.record_line({"record": st, "now_utc": utc("2026-12-07 08:42")})
        self.assertTrue(line.startswith("NSE data recorder: Fri 04 Dec: all 12 files saved"))
        self.assertIsNone(progress.record_line({"record": None, "now_utc": utc("2026-12-07 08:42")}))
        bad = progress.record_line({"record": {"last_run": "garbage"}, "now_utc": utc("2026-12-07 08:42")})
        self.assertTrue(bad.startswith("!!"))


if __name__ == "__main__":
    unittest.main()
