"""The morning triage (autopilot/triage.py) and how the deep pre-market uses it: off by default (every company is
read, the triage only recorded), on reads only the companies with something new plus a seeded random sample, and
anything missing means every company is read."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from _load import ROOT

sys.path.insert(0, os.path.join(ROOT, "autopilot"))
import autopilot_common as ac  # noqa: E402
import deepscan  # noqa: E402
import triage  # noqa: E402

DAY, PREV = "2026-11-23", "2026-11-20"


def quiet():
    return {"price": {"change_1d_pct": 0.4, "volume_x": 1.1},
            "filings": [{"time_ist": "2026-11-19 20:00 IST", "subject": "Acquisition", "important": True,
                         "tags": ["deal"]}],
            "events": {"board_meetings": [{"date": "2026-12-05", "days": 12}], "actions": []},
            "deals": [], "fo_ban": {"banned": False}}


class Rules(unittest.TestCase):
    def test_nothing_new_means_not_read(self):
        self.assertEqual(triage.triggers(quiet(), DAY, PREV), [])

    def test_each_trigger(self):
        d = quiet()
        d["filings"].append({"time_ist": "2026-11-21 10:00 IST", "subject": "Resignation of Director",
                             "important": False, "tags": []})
        d["filings"].append({"time_ist": "2026-11-21 11:00 IST", "subject": "Copy of Newspaper Publication",
                             "important": False, "tags": []})
        d["price"] = {"change_1d_pct": -4.2, "volume_x": 3.0}
        d["events"]["board_meetings"].append({"date": DAY, "days": 0, "purpose": "Fund Raising"})
        d["deals"] = [{"client": "X"}]
        d["fo_ban"] = {"banned": True}
        why = " | ".join(triage.triggers(d, DAY, PREV))
        for part in ("filing: Resignation of Director", "moved -4.2%", "volume 3.0x", "board meeting today",
                     "bulk/block deal", "F&O ban"):
            self.assertIn(part, why)
        self.assertNotIn("Newspaper", why)             # routine filings do not count
        self.assertNotIn("Acquisition", why)           # filed before the last close: already known

    def test_unknown_stocks_are_read(self):
        self.assertEqual(triage.triggers(None, DAY, PREV), ["no stock file"])
        self.assertIn("stock file empty", triage.triggers({"filings": []}, DAY, PREV))
        self.assertIn("price unreadable", triage.triggers({"price": {"change_1d_pct": "x"}}, DAY, PREV))

    def test_settings_fill_in_and_anything_but_on_is_off(self):
        self.assertEqual(triage.settings({})["mode"], "off")
        s = triage.settings({"triage": {"mode": "ON", "sample": 3}})
        self.assertEqual((s["mode"], s["sample"], s["move_pct"]), ("on", 3, 3.0))
        self.assertEqual(triage.settings({"triage": {"mode": "yes"}})["mode"], "off")

    def test_the_sample_is_seeded_by_the_day(self):
        ds = {"S%02d" % i: quiet() for i in range(30)}
        a = triage.pick(ds, DAY, PREV, {"sample": 5})
        b = triage.pick(ds, DAY, PREV, {"sample": 5})
        c = triage.pick(ds, "2026-11-24", PREV, {"sample": 5})
        self.assertEqual(a["sample"], b["sample"])
        self.assertNotEqual(a["sample"], c["sample"])
        self.assertEqual((len(a["read"]), len(a["quiet"]), a["applied"]), (5, 25, False))

    def test_sit_outs_carry_forward(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        for d, sym in (("2026-11-17", "OLD"), ("2026-11-18", "A"), ("2026-11-19", "B"), ("2026-11-20", "C")):
            ac.write_json(os.path.join(root, d, "vetoes.json"), {"vetoes": [{"symbol": sym}]})
        ac.write_json(os.path.join(root, "2026-11-20", "deep", "vetoes.json"), {"vetoes": [{"symbol": "D"}]})
        sat = triage.recent_sit_outs(root, DAY, 3, ac.read_json)
        self.assertEqual(sorted(sat), ["A", "B", "C", "D"])           # OLD is four sessions back
        doc = triage.pick({"A": quiet(), "Z": quiet()}, DAY, PREV, {"sample": 0}, sat)
        self.assertEqual(doc["read"], ["A"])
        self.assertIn("story may still be running", doc["why"]["A"][0])


class InTheDeepRun(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        p = mock.patch.dict(os.environ, {"NSE_TEST_MODE": "1", "NSE_TRADER_HOME": self.home})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.home)
        self.dd = deepscan.deep_dir(self.home, DAY)
        syms = ["INFY", "M&M", "TCS", "WIPRO"]
        ac.write_json(os.path.join(self.dd, "data", "universe.json"),
                      {"nifty50": [{"symbol": s, "name": s, "industry": "IT"} for s in syms], "nifty500": []})
        for s in syms:
            ac.write_json(os.path.join(self.dd, "stocks", s.replace("&", "_") + ".json"), quiet())
        busy = quiet()
        busy["price"] = {"change_1d_pct": 5.0, "volume_x": 1.0}
        ac.write_json(os.path.join(self.dd, "stocks", "M_M.json"), busy)

    def day(self, **tri):
        s = {"deep": {"enabled": True, "triage": tri}} if tri else {"deep": {"enabled": True}}
        return deepscan.Day(self.home, DAY, s, {}, mail_on=False, log=lambda m: None)

    def test_off_by_default_reads_everyone_and_records(self):
        d = self.day()
        self.assertIn("recorded only", d.run_triage())
        self.assertEqual(len(d.researched()), 4)
        t = ac.read_json(os.path.join(self.dd, "triage.json"))
        self.assertEqual((t["mode"], t["applied"], list(t["why"])), ("off", False, ["M&M"]))
        self.assertIsNone(d.triaged())

    def test_on_reads_only_the_picked(self):
        d = self.day(mode="on", sample=1)
        d.run_triage()
        got = [c["symbol"] for c in d.researched()]
        self.assertIn("M&M", got)
        self.assertEqual(len(got), 2)                                  # M&M and one drawn at random
        with mock.patch.object(deepscan, "compact_global", return_value={}):
            p = d.cio_payload()
        status = {c["symbol"]: c["desk_status"] for c in p["company_desks"]}
        self.assertEqual(sum(1 for v in status.values() if v.startswith("not read today")), 2)
        self.assertEqual(p["triage"]["read"], got)

    def test_on_without_a_triage_reads_everyone(self):
        d = self.day(mode="on")
        self.assertEqual(len(d.researched()), 4)                       # no triage.json: read them all
        ac.write_json(os.path.join(self.dd, "triage.json"), {"day": "2026-11-20", "read": ["INFY"]})
        self.assertEqual(len(d.researched()), 4)                       # another day's triage is not used

    def test_a_failing_triage_never_stops_the_run(self):
        d = self.day(mode="on")
        with mock.patch.object(triage, "pick", side_effect=RuntimeError("boom")):
            d.step("phase1", "triage", d.run_triage)
        self.assertFalse(d.st["phase1"]["steps"]["triage"]["ok"])
        self.assertEqual(len(d.researched()), 4)


if __name__ == "__main__":
    unittest.main()
