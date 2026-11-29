#!/usr/bin/env python3
"""Tests for agent_daily: the calendar, and where the chain stops.

The holiday list is the part that rots. These tests pin the dates that matter and assert
that running off the end of the list is noisy rather than silent.
"""

import datetime
import unittest

import agent_daily as ad


def d(s):
    return datetime.date.fromisoformat(s)


class TestMarketCalendar(unittest.TestCase):
    def test_a_plain_weekday_is_a_market_day(self):
        self.assertTrue(ad.is_market_day(d("2026-10-05")))     # Monday

    def test_weekends_are_not(self):
        self.assertFalse(ad.is_market_day(d("2026-10-03")))    # Saturday
        self.assertFalse(ad.is_market_day(d("2026-10-04")))    # Sunday

    def test_listed_holidays_are_not(self):
        for day in ("2026-11-26", "2026-12-25", "2026-07-03", "2027-03-26"):
            self.assertFalse(ad.is_market_day(d(day)), day)

    def test_the_day_after_thanksgiving_is_a_market_day(self):
        """A half day, but the market trades and the snapshot updates."""
        self.assertTrue(ad.is_market_day(d("2026-11-27")))

    def test_every_listed_holiday_is_a_weekday(self):
        """A holiday listed on a weekend means the observed-date rule was misapplied."""
        for day in ad.NYSE_HOLIDAYS:
            self.assertLess(d(day).weekday(), 5, day)

    def test_holiday_list_covers_both_years_fully(self):
        for year in ("2026", "2027"):
            got = [h for h in ad.NYSE_HOLIDAYS if h.startswith(year)]
            self.assertEqual(len(got), 10, "%s has %d holidays" % (year, len(got)))

    def test_running_off_the_end_of_the_list_is_detected(self):
        self.assertFalse(ad.holidays_are_stale(d("2027-12-31")))
        self.assertTrue(ad.holidays_are_stale(d("2028-01-03")))


class _FakeProc:
    def __init__(self, rc, lines=()):
        self.returncode = rc
        self.stdout = iter(lines)

    def wait(self):
        return self.returncode


class TestStepChain(unittest.TestCase):
    def _patch(self, factory):
        import subprocess
        real = subprocess.Popen
        subprocess.Popen = factory
        self.addCleanup(lambda: setattr(subprocess, "Popen", real))

    def test_a_failing_step_stops_the_chain(self):
        ran = []
        self._patch(lambda cmd, **kw: (ran.append(cmd[0]),
                                       _FakeProc(0 if cmd[0] == "ok" else 3))[1])
        name, rc = ad.run_steps([ad.Step("first", ["ok"]),
                                 ad.Step("second", ["bad"]),
                                 ad.Step("third", ["ok"])], lambda m: None)
        self.assertEqual(name, "second")
        self.assertEqual(rc, 3)
        self.assertEqual(ran, ["ok", "bad"])

    def test_a_tolerated_rc_does_not_stop_the_chain(self):
        """The planner exits 1 when it refuses; that is an outcome, not a failure."""
        self._patch(lambda cmd, **kw: _FakeProc(1))
        name, _ = ad.run_steps([ad.Step("decide", ["x"], tolerate=(1,)),
                                ad.Step("execute", ["y"], tolerate=(1,))], lambda m: None)
        self.assertIsNone(name)

    def test_output_is_logged_line_by_line_as_it_arrives(self):
        seen = []
        self._patch(lambda cmd, **kw: _FakeProc(0, ["one\n", "two\n"]))
        ad.run_steps([ad.Step("capture", ["x"])], seen.append)
        self.assertIn("  one", seen)
        self.assertIn("  two", seen)

    def test_children_are_unbuffered(self):
        """A block-buffered child would defeat the streaming this exists for."""
        envs = []
        self._patch(lambda cmd, **kw: (envs.append(kw.get("env") or {}), _FakeProc(0))[1])
        ad.run_steps([ad.Step("capture", ["x"])], lambda m: None)
        self.assertEqual(envs[0].get("PYTHONUNBUFFERED"), "1")


class TestRecordIntent(unittest.TestCase):
    """Why a new position was chosen, or a holding sold, is recorded -- but only if real."""

    def _files(self, items, results, state):
        import json, os, tempfile
        d = tempfile.mkdtemp()
        paths = {}
        for name, obj in (("plan", {"items": items}), ("results", {"results": results}),
                          ("state", state)):
            paths[name] = os.path.join(d, name + ".json")
            with open(paths[name], "w") as fh:
                json.dump(obj, fh)
        return paths

    def _run(self, items, results, state):
        import json
        p = self._files(items, results, state)
        n = ad.record_intent(p["state"], p["plan"], p["results"], "2026-10-06",
                             log=lambda m: None)
        with open(p["state"]) as fh:
            return n, json.load(fh)

    NEW = {"action": "place_buy", "ticker": "SLDE", "new_position": True, "shares": 17,
           "limit_price": 23.55, "target_total": 410.19, "sector": "Utilities",
           "rule": "NEW POSITION in an empty slot: SLDE, rank 2"}
    BREAK = {"action": "place_sell", "ticker": "KSPI", "reason": "thesis_break",
             "rule": "THESIS BREAK confirmed (roe)"}

    def test_a_confirmed_new_position_is_recorded_as_pending(self):
        n, st = self._run([self.NEW], [{"ticker": "SLDE", "action": "place_buy",
                                        "verified": True}], {})
        self.assertEqual(n, 1)
        self.assertEqual(st["SLDE"]["status"], "pending")
        self.assertEqual(st["SLDE"]["target_total"], 410.19)
        self.assertIn("rank 2", st["SLDE"]["note"])

    def test_an_unverified_order_is_never_recorded(self):
        n, st = self._run([self.NEW], [{"ticker": "SLDE", "action": "place_buy",
                                        "verified": False}], {})
        self.assertEqual(n, 0)
        self.assertNotIn("SLDE", st)

    def test_a_thesis_break_sale_is_noted_on_the_existing_record(self):
        n, st = self._run([self.BREAK], [{"ticker": "KSPI", "action": "place_sell",
                                          "verified": True}],
                          {"KSPI": {"ticker": "KSPI", "note": "why it was bought"}})
        self.assertIn("why it was bought", st["KSPI"]["note"])
        self.assertIn("SOLD ON THESIS BREAK", st["KSPI"]["note"])

    def test_ordinary_orders_leave_the_file_alone(self):
        top_up = {"action": "place_buy", "ticker": "HRTG", "rule": "top-up"}
        n, st = self._run([top_up], [{"ticker": "HRTG", "action": "place_buy",
                                      "verified": True}], {"HRTG": {"note": "x"}})
        self.assertEqual(n, 0)
        self.assertEqual(st, {"HRTG": {"note": "x"}})


class TestAuthFirst(unittest.TestCase):
    def test_auth_runs_first_and_a_failure_stops_the_run(self):
        import tempfile
        from unittest import mock
        calls = []

        def fake(steps, log, env=None, st=None):
            calls.append([x.name for x in steps])
            return ("auth", 1) if len(calls) == 1 else (None, 0)
        with mock.patch.object(ad, "run_steps", side_effect=fake), \
                mock.patch.object(ad.os, "chdir"):
            rc = ad.main(["--account", "1", "--runs-dir", tempfile.mkdtemp(),
                          "--date", "2026-10-08", "--repo", tempfile.mkdtemp()])
        self.assertEqual(rc, 1)
        self.assertEqual(calls[0][:2], ["auth", "capture"])
        self.assertIn("notify", calls[1])


if __name__ == "__main__":
    unittest.main()
