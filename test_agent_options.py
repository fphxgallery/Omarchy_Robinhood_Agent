#!/usr/bin/env python3
"""Tests for agent_options: report-only put lines, read-only tools, never fatal."""

import json
import os
import tempfile
import unittest
from unittest import mock

import agent_options as ao

T = ao.tools("p__")


def inst(strike, iid=None, **kw):
    return dict({"id": iid or "id-%s" % strike, "strike_price": "%.4f" % strike,
                 "type": "put", "state": "active", "tradability": "tradable"}, **kw)


QUOTE = {"instrument_id": "id-60.0", "bid_price": "0.650000", "ask_price": "2.000000",
         "mark_price": "1.325000", "open_interest": 3, "volume": 0, "delta": "-0.26",
         "implied_volatility": "0.42", "updated_at": "2026-12-15T17:22:37Z"}


def fake_caller(chains, instruments, quotes, calls=None):
    def caller(tool, args):
        if calls is not None:
            calls.append((tool, args))
        if tool == T["chains"]:
            return {"data": {"chains": chains}}
        if tool == T["instruments"]:
            return {"data": instruments(args) if callable(instruments)
                    else {"instruments": instruments}}
        if tool == T["quotes"]:
            return {"data": {"results": [{"quote": q} for q in quotes]}}
        raise AssertionError(tool)
    return caller


PLAN = {"generated_for": "2026-12-15", "slot": 603.25,
        "positions": [{"ticker": "TNK"}],
        "open_buys": [{"ticker": "MMS", "price": 61.97, "held": False},
                      {"ticker": "TNK", "price": 81.97, "held": True}],
        "items": [{"action": "place_buy", "ticker": "DDI", "limit_price": 16.17},
                  {"action": "place_sell", "ticker": "XYZ", "limit_price": 9}]}


class TestTools(unittest.TestCase):
    def test_only_read_tools_spelled_out(self):
        self.assertEqual(sorted(T.values()), ["p__get_option_chains",
                                              "p__get_option_instruments",
                                              "p__get_option_quotes"])
        for name in T.values():
            self.assertNotIn("place", name)
            self.assertNotIn("cancel", name)


class TestCandidates(unittest.TestCase):
    def test_new_names_only_resting_first(self):
        self.assertEqual(ao.candidates(PLAN), [("MMS", 61.97), ("DDI", 16.17)])


class TestPickers(unittest.TestCase):
    def test_expiry_nearest_35_inside_window(self):
        dates = ["2026-12-18", "2027-01-15", "2027-01-22", "2027-04-16"]
        self.assertEqual(ao.pick_expiry(dates, "2026-12-15"), ("2027-01-22", 38))

    def test_no_expiry_in_window(self):
        self.assertIsNone(ao.pick_expiry(["2026-12-18", "2027-04-16"], "2026-12-15"))

    def test_strike_highest_at_or_below_buy_price(self):
        got = ao.pick_strike([inst(55.0), inst(60.0), inst(65.0)], 61.97)
        self.assertEqual(got["strike_price"], "60.0000")

    def test_strike_skips_untradable_and_calls(self):
        got = ao.pick_strike([inst(55.0), inst(60.0, tradability="untradable"),
                              inst(57.5, type="call")], 61.97)
        self.assertEqual(got["strike_price"], "55.0000")

    def test_no_strike_low_enough(self):
        self.assertIsNone(ao.pick_strike([inst(20.0)], 16.17))


class TestLine(unittest.TestCase):
    def test_numbers_use_the_bid_and_count_slots(self):
        r = ao.line("MMS", 61.97, 603.25, inst(60.0), QUOTE, "2027-01-15", 31)
        self.assertEqual(r["premium"], 65.0)
        self.assertEqual(r["collateral"], 6000.0)
        self.assertEqual(r["slots_needed"], 9.9)
        self.assertEqual(r["return_pct"], 1.08)
        self.assertEqual(r["annualized_pct"], 12.8)
        self.assertEqual(r["cost_if_assigned"], 59.35)
        self.assertEqual(r["spread_pct_of_mark"], 102.0)
        self.assertIn("MMS put 2027-01-15 60.00 (31d): bid 0.65", ao.text(r))

    def test_no_bid_is_noted_not_priced(self):
        r = ao.line("MMS", 61.97, 603.25, inst(55.0), dict(QUOTE, bid_price="0.000000"),
                    "2027-01-15", 31)
        self.assertNotIn("premium", r)
        self.assertIn("no bid", r["note"])
        self.assertIn("no bid", ao.text(r))


class TestCollect(unittest.TestCase):
    def test_full_path_three_calls_per_name(self):
        calls = []
        caller = fake_caller([{"symbol": "MMS", "expiration_dates": ["2026-12-18", "2027-01-15"]}],
                             [inst(55.0), inst(60.0), inst(65.0)], [QUOTE], calls)
        plan = dict(PLAN, items=[])
        out = ao.collect(plan, caller=caller, T=T, log=lambda s: None)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["strike"], 60.0)
        self.assertEqual(out[0]["dte"], 31)
        self.assertEqual([c[0] for c in calls], [T["chains"], T["instruments"], T["quotes"]])
        self.assertEqual(calls[1][1], {"chain_symbol": "MMS", "expiration_dates": "2027-01-15",
                                       "type": "put"})
        self.assertEqual(calls[2][1], {"instrument_ids": ["id-60.0"]})

    def test_instrument_pages_are_followed(self):
        def pages(args):
            if "cursor" not in args:
                return {"instruments": [inst(70.0)], "next": "c2"}
            return {"instruments": [inst(60.0)], "next": None}
        caller = fake_caller([{"symbol": "MMS", "expiration_dates": ["2027-01-15"]}],
                             pages, [QUOTE])
        out = ao.collect(dict(PLAN, items=[]), caller=caller, T=T, log=lambda s: None)
        self.assertEqual(out[0]["strike"], 60.0)

    def test_no_options_and_failures_are_notes(self):
        def caller(tool, args):
            if args.get("underlying_symbol") == "DDI":
                raise RuntimeError("broker down")
            return {"data": {"chains": []}}
        out = ao.collect(PLAN, caller=caller, T=T, log=lambda s: None)
        self.assertEqual(out[0]["note"], "no listed options")
        self.assertIn("skipped: broker down", out[1]["note"])

    def test_names_over_the_cap_are_listed_unchecked(self):
        plan = {"generated_for": "2026-12-15", "slot": 600,
                "items": [{"action": "place_buy", "ticker": "T%d" % i, "limit_price": 10}
                          for i in range(ao.MAX_NAMES + 2)]}
        caller = fake_caller([], [], [])
        out = ao.collect(plan, caller=caller, T=T, log=lambda s: None)
        self.assertEqual(len(out), ao.MAX_NAMES + 2)
        self.assertIn("not checked", out[-1]["note"])


class TestMain(unittest.TestCase):
    def test_writes_beside_the_plan_and_never_fails(self):
        with tempfile.TemporaryDirectory() as d:
            plan_path = os.path.join(d, "plan_2026-12-15.json")
            with open(plan_path, "w") as fh:
                json.dump(PLAN, fh)
            with mock.patch.object(ao.af, "call", side_effect=RuntimeError("no broker")):
                self.assertEqual(ao.main(["--plan", plan_path]), 0)
            with open(os.path.join(d, "options_2026-12-15.json")) as fh:
                got = json.load(fh)
            self.assertEqual([r["ticker"] for r in got["puts"]], ["MMS", "DDI"])
            self.assertEqual(ao.main(["--plan", os.path.join(d, "missing.json")]), 0)


if __name__ == "__main__":
    unittest.main()
