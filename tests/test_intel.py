"""The intraday-news research tool (autopilot/intel.py): NSE subjects sorted into categories, the morning triggers
that decide which companies need a model, and the event study's prices taken only from finished minutes."""

import datetime
import os
import sys
import tempfile
import unittest

from _load import ROOT

sys.path.insert(0, os.path.join(ROOT, "autopilot"))
import intel  # noqa: E402
import market  # noqa: E402

nc = market.nc
DAY = "2026-11-20"


class Categories(unittest.TestCase):
    def test_subjects(self):
        self.assertEqual(intel.category("Outcome of Board Meeting"), "board_outcome")
        self.assertEqual(intel.category("Board Meeting Intimation"), "board_intimation")
        self.assertEqual(intel.category("Resignation of Director/KMP/SMP"), "management")
        self.assertEqual(intel.category("Copy of Newspaper Publication"), "routine")
        self.assertEqual(intel.category("Analysts/Institutional Investor Meet/Con. Call Updates"), "analyst_meet")
        self.assertEqual(intel.category("Updates"), "updates")
        self.assertIn("board_outcome", intel.MATERIAL)
        self.assertNotIn("routine", intel.MATERIAL)


class Triggers(unittest.TestCase):
    def quiet(self):
        return {"price": {"change_1d_pct": 0.4, "volume_x": 1.1}, "filings": [
            {"time_ist": "2026-11-18 20:00 IST", "subject": "Acquisition", "important": True, "tags": ["deal"]}],
            "events": {"board_meetings": [{"date": "2026-12-05", "days": 15}], "actions": []},
            "deals": [], "fo_ban": {"banned": False}, "headlines": []}

    def test_nothing_new_means_no_model(self):
        self.assertEqual(intel.triggers(self.quiet(), DAY, "2026-11-19"), [])

    def test_each_trigger(self):
        d = self.quiet()
        d["filings"].append({"time_ist": "2026-11-19 16:10 IST", "subject": "Outcome of Board Meeting",
                             "important": False, "tags": []})
        d["price"] = {"change_1d_pct": -4.2, "volume_x": 3.0}
        d["events"]["board_meetings"].append({"date": DAY, "days": 0, "purpose": "Fund Raising"})
        d["deals"] = [{"client": "X"}]
        d["fo_ban"] = {"banned": True}
        why = " | ".join(intel.triggers(d, DAY, "2026-11-19"))
        for part in ("filing: Outcome of Board Meeting", "moved -4.2%", "volume 3.0x", "board meeting today",
                     "bulk/block deal", "F&O ban"):
            self.assertIn(part, why)
        self.assertNotIn("Acquisition", why)              # filed before the previous close: already known

    def test_no_stock_file_is_read(self):
        self.assertEqual(intel.triggers(None, DAY, "2026-11-19"), ["no stock file"])

    def test_refined_adds_headlines_and_running_stories(self):
        d = self.quiet()
        d["headlines"] = [{"time_ist": "2026-11-20 07:00 IST", "title": "Subsidiary lists today", "tags": ["fund raising"]}]
        self.assertEqual(intel.triggers(d, DAY, "2026-11-19"), [])
        why = intel.triggers(d, DAY, "2026-11-19", refined=True, recent=["2026-11-18"])
        self.assertTrue(any(w.startswith("tagged headline") for w in why))
        self.assertTrue(any("story still running" in w for w in why))


class FinishedMinutes(unittest.TestCase):
    def test_prices_come_only_from_finished_bars(self):
        home = tempfile.mkdtemp()
        t0 = int((nc.to_utc(datetime.datetime(2026, 11, 20, 10, 0)) - datetime.datetime(1970, 1, 1)).total_seconds())
        bars = [[t0 + 60 * i, 100 + i, 101 + i, 99 + i, 100.5 + i, 10] for i in range(30)]
        market.write_day(home, "INFY", "1m", DAY, bars, "t")
        b = intel.Bars(home)
        # acting at 10:05 means the last finished bar is 10:04's (its close 104.5), never the 10:05 bar itself
        self.assertEqual(b.close_before("INFY", DAY, 10 * 60 + 5), 104.5)
        self.assertIsNone(b.close_before("INFY", DAY, 9 * 60 + 30))
        self.assertAlmostEqual(intel.move(b, "INFY", DAY, 10 * 60 + 5, 5), 109.5 / 104.5 - 1)


if __name__ == "__main__":
    unittest.main()
