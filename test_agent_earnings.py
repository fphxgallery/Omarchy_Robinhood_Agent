#!/usr/bin/env python3
"""Tests for agent_earnings: report-only dates, one read-only call, never fatal."""

import json
import os
import tempfile
import unittest
from unittest import mock

import agent_earnings as ae
import agent_fetch as af
import agent_web as aw

DAY = "2027-01-20"
PLAN = {"generated_for": DAY,
        "positions": [{"ticker": "NRIM", "days_to_earnings": -90},
                      {"ticker": "SMCI", "days_to_earnings": 2}],
        "open_buys": [{"ticker": "YELP", "price": 20.0}],
        "items": [{"ticker": "APAM", "action": "place_buy"},
                  {"ticker": "BBW", "action": "place_sell"}]}


def rep(t, date, actual=None, est="0.66", verified=False, timing="pm"):
    return {"symbol": t, "eps": {"estimate": est, "actual": actual},
            "report": {"date": date, "timing": timing, "verified": verified}}


def payload(*rows):
    return {"data": {"results": list(rows)}}


class TestCollect(unittest.TestCase):
    def test_one_call_with_the_plans_names(self):
        calls = []

        def caller(tool, args):
            calls.append((tool, args))
            return payload(rep("NRIM", "2027-01-22"))
        rows = ae.collect(PLAN, DAY, caller=caller, tool_name="p__get_earnings_calendar")
        self.assertEqual(calls, [("p__get_earnings_calendar", {
            "start_date": "2027-01-13", "days": 31,
            "symbols": ["APAM", "NRIM", "SMCI", "YELP"]})])
        self.assertEqual(rows, [{
            "ticker": "NRIM", "date": "2027-01-22", "days_to_report": 2, "timing": "pm",
            "confirmed": False, "eps_estimate": 0.66, "eps_actual": None,
            "finviz_date": "2026-10-22"}])

    def test_no_names_makes_no_call(self):
        self.assertEqual(ae.collect({}, DAY, caller=mock.Mock(side_effect=AssertionError)), [])

    def test_bad_reply_is_retried_and_empty_is_fine(self):
        replies = [{"data": {"symbols": ["NRIM"]}}, payload()]
        self.assertEqual(ae.collect(PLAN, DAY, caller=lambda t, a: replies.pop(0),
                                    sleep=lambda s: None), [])
        self.assertEqual(replies, [])

    def test_drops_strangers_bad_rows_and_dates_outside_the_window(self):
        rows = ae.parse(payload(rep("TSLA", "2027-01-22"), {"symbol": "NRIM"}, None,
                                rep("NRIM", "soon"), rep("NRIM", "2027-06-01"),
                                rep("SMCI", "2027-01-01"), rep("YELP", "2027-01-19", "0.7")),
                        PLAN, DAY)
        self.assertEqual([r["ticker"] for r in rows], ["YELP"])


class TestMain(unittest.TestCase):
    def run_main(self, caller):
        with tempfile.TemporaryDirectory() as d:
            run = os.path.join(d, DAY)
            os.mkdir(run)
            plan = os.path.join(run, "plan.json")
            with open(plan, "w") as fh:
                json.dump(PLAN, fh)
            with mock.patch.object(af, "_checked", side_effect=caller):
                rc = ae.main(["--plan", plan])
            return rc, ae.load(d, DAY)

    def test_writes_and_loads(self):
        rc, rows = self.run_main(lambda *a: payload(rep("NRIM", "2027-01-22")))
        self.assertEqual((rc, len(rows)), (0, 1))

    def test_a_failure_is_never_fatal(self):
        self.assertEqual(self.run_main(af.FetchError("no")), (0, []))


class TestDashboard(unittest.TestCase):
    def lines(self, *rows):
        return [h for _, h in aw.earnings_lines(PLAN, ae.parse(payload(*rows), PLAN, DAY))]

    def test_upcoming_only_when_finviz_differs(self):
        out = self.lines(rep("NRIM", "2027-01-22"), rep("SMCI", "2027-01-22", verified=True))
        self.assertEqual(out, ["<b>NRIM</b> reports Fri Jan 22 after close per Robinhood "
                               "(tentative); Finviz has 2026-10-22"])

    def test_result_just_out(self):
        self.assertEqual(self.lines(rep("YELP", "2027-01-19", "0.7"),
                                    rep("APAM", "2027-01-14", "1.0")),
                         ["<b>YELP</b> reported Tue Jan 19: EPS 0.70 vs 0.66 expected "
                          "(Robinhood)"])

    def test_far_reports_wait_and_the_card_takes_them(self):
        self.assertEqual(self.lines(rep("APAM", "2027-02-02")), [])
        rows = ae.parse(payload(rep("NRIM", "2027-01-22")), PLAN, DAY)
        self.assertTrue(any("per Robinhood" in h for _, h in aw.coming_up(PLAN, earnings=rows)))
        self.assertFalse(any("per Robinhood" in h for _, h in aw.coming_up(PLAN)))


if __name__ == "__main__":
    unittest.main()
