"""The heartbeat (progress.heartbeat): off without a URL; with one, a ping every few minutes while all is well and
an immediate <url>/fail with the reason when the morning mail would flag a problem; a monitor that cannot be
reached never stops the progress mail."""

import datetime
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

URL = "https://hc-ping.com/test-uuid"
SUNDAY = datetime.datetime(2026, 11, 29, 18, 0)           # 23:30 IST, a closed day
MONDAY_1030 = datetime.datetime(2026, 11, 30, 5, 0)       # 10:30 IST, in the session
GOOD_JOBS = {"tick": {"loaded": True, "pid": None, "last_exit": 0}, "awake": {"loaded": True, "pid": 2732}}


class Heartbeat(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        p = mock.patch.dict(os.environ, {"NSE_TEST_MODE": "1", "NSE_TRADER_HOME": self.home})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.home)
        self.settings = ac.load_settings(self.home)
        self.settings["heartbeat"] = {"url": URL, "every_min": 5}
        self.cfg = {"broker": "paper", "autopilot": True}
        self.calls = []

    def ping(self, url, body):
        self.calls.append((url, body.decode()))
        return 200

    def beat(self, now, jobs=GOOD_JOBS, running=False, settings=None):
        return progress.heartbeat(self.home, settings or self.settings, self.cfg, now, jobs=jobs, running=running,
                                  ping=self.ping)

    def test_off_without_a_url(self):
        s = dict(self.settings, heartbeat={})
        self.assertIsNone(self.beat(SUNDAY, settings=s))
        s = dict(self.settings, heartbeat={"url": "http://not-https.example"})
        self.assertIsNone(self.beat(SUNDAY, settings=s))
        self.assertEqual(self.calls, [])

    def test_all_well_pings_every_few_minutes(self):
        self.assertEqual(self.beat(SUNDAY), "ok")
        self.assertIsNone(self.beat(SUNDAY + datetime.timedelta(minutes=3)))
        self.assertEqual(self.beat(SUNDAY + datetime.timedelta(minutes=5)), "ok")
        self.assertEqual([u for u, _ in self.calls], [URL, URL])

    def test_a_problem_pings_fail_at_once_with_the_reason(self):
        self.beat(SUNDAY)
        no_awake = {"tick": GOOD_JOBS["tick"], "awake": {"loaded": True, "pid": None}}
        self.assertEqual(self.beat(SUNDAY + datetime.timedelta(minutes=1), jobs=no_awake), "fail")
        url, body = self.calls[-1]
        self.assertEqual(url, URL + "/fail")
        self.assertIn("keep-awake", body)

    def test_no_tick_in_the_session_is_a_problem(self):
        ac.write_json(os.path.join(ac.day_dir(self.home, "2026-11-30"), "state.json"),
                      {"date": "2026-11-30", "phases": {}, "ticks": ["10:10"]})
        self.assertEqual(self.beat(MONDAY_1030), "fail")
        self.assertIn("10:10", self.calls[-1][1])

    def test_an_unreachable_monitor_never_raises(self):
        def down(url, body):
            raise OSError("no route to host")
        got = progress.heartbeat(self.home, self.settings, self.cfg, SUNDAY, jobs=GOOD_JOBS, running=False,
                                 ping=down)
        self.assertTrue(got.startswith("error:"))


if __name__ == "__main__":
    unittest.main()
