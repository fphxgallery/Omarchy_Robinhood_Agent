#!/usr/bin/env python3
"""Tests for the backtest lab: the replay's fill model, the overrides, the queue's limits."""

import gzip
import json
import os
import tempfile
import types
import unittest

import agent_replay as ar
import agent_value
import universe_screen

DATES = ["2026-10-%02d" % d for d in range(1, 29)]


def _snaps(prices):
    """One row per snapshot for ticker AAA at the given closes."""
    return [(d, [{"ticker": "AAA", "price": p}]) for d, p in zip(DATES, prices)]


def _stub(items_by_day):
    """A planner that returns fixed items on given days, recording what it was passed."""
    calls = []

    def plan(rows, asof, state, positions, orders, account, **kw):
        calls.append({"asof": asof, "positions": positions, "orders": orders,
                      "account": account, "kw": kw})
        return {"items": items_by_day.get(asof, []), "refusals": []}
    return types.SimpleNamespace(plan=plan, REBUY_COOLDOWN_DAYS=30,
                                 REPRICE_LOWER_SNAPSHOTS=3,
                                 month_ago_date=agent_value.month_ago_date), calls


def _buy(price, shares=10, tif="gtc"):
    return {"action": "place_buy", "ticker": "AAA", "shares": shares, "limit_price": price,
            "time_in_force": tif, "target_total": price * shares}


def _sell(price, shares=10, tif="gtc"):
    return {"action": "place_sell", "ticker": "AAA", "shares": shares, "limit_price": price,
            "time_in_force": tif}


class TestFillModel(unittest.TestCase):
    def test_buy_fills_at_the_limit_when_the_close_is_within_one_percent(self):
        av, _ = _stub({DATES[0]: [_buy(10.0)]})
        r = ar.replay(av, _snaps([11, 10.09, 12]), start_cash=1000)
        self.assertEqual(r["log"], [[DATES[1], "buy", "AAA", 10.0, 10.0]])
        self.assertAlmostEqual(r["curve"][1]["cash"], 900.0)
        self.assertAlmostEqual(r["curve"][2]["value"], 900 + 120.0)

    def test_buy_does_not_fill_above_the_band(self):
        av, _ = _stub({DATES[0]: [_buy(10.0)]})
        r = ar.replay(av, _snaps([11, 10.2, 10.11]), start_cash=1000)
        self.assertEqual(r["log"], [])

    def test_unfilled_day_order_expires(self):
        av, calls = _stub({DATES[0]: [_buy(10.0, tif="gfd")]})
        r = ar.replay(av, _snaps([11, 11, 9]), start_cash=1000)
        self.assertEqual(r["log"], [])
        self.assertEqual(calls[1]["orders"], {})

    def test_sell_fills_and_records_the_sale(self):
        av, calls = _stub({DATES[0]: [_buy(10.0)], DATES[1]: [_sell(15.0)]})
        r = ar.replay(av, _snaps([10, 10, 14.9, 14.9]), start_cash=1000)
        self.assertEqual([x[1] for x in r["log"]], ["buy", "sell"])
        self.assertAlmostEqual(r["curve"][-1]["value"], 1000 + 50.0)
        self.assertEqual(calls[3]["kw"]["recent_sales"], {"AAA": DATES[2]})
        self.assertEqual(ar.contributions(r), {"AAA": 50.0})

    def test_the_planner_gets_prior_older_and_month_ago_snapshots(self):
        av, calls = _stub({})
        ar.replay(av, _snaps([10] * 28), start_cash=1000)
        kw = calls[5]["kw"]
        self.assertEqual(kw["prior_asof"], DATES[4])
        self.assertEqual(kw["older_asofs"], [DATES[3]])   # as the daily run passes them
        self.assertIsNone(calls[0]["kw"]["prior_asof"])
        self.assertEqual(calls[27]["kw"]["month_ago_asof"],
                         agent_value.month_ago_date(DATES, DATES[27]))

    def test_summary(self):
        av, _ = _stub({DATES[0]: [_buy(10.0)]})
        s = ar.summarize(ar.replay(av, _snaps([10, 10, 5, 10]), start_cash=1000))
        self.assertEqual(s["buys"], 1)
        self.assertEqual(s["return_pct"], 0.0)
        self.assertEqual(s["max_drawdown_pct"], -5.0)


class TestOverrides(unittest.TestCase):
    def test_settings_land_on_fresh_copies_and_never_on_the_live_modules(self):
        av = ar.build_planner({"target_pe": 15, "slots": 30}, tag="t1")
        self.assertEqual(av.us.TARGET_PE, 15)
        self.assertEqual(av.SLOTS, 30)
        self.assertIsNot(av.us, universe_screen)
        self.assertEqual(universe_screen.TARGET_PE, 12.5)
        self.assertEqual(agent_value.SLOTS, 25)

    def test_live_settings_read_the_code(self):
        live = ar.live_settings()
        self.assertEqual(live["target_pe"], universe_screen.TARGET_PE)
        self.assertEqual(live["rank_limit"], agent_value.NEW_POSITION_RANK_LIMIT)
        self.assertEqual(set(live), set(ar.SETTINGS))

    def test_graham_uses_peg_implied_growth_capped(self):
        av = ar.build_planner({}, {"fair_value": "graham"}, tag="t2")
        v = av.us.buy_below_price({"price": 10.0, "pe": 10.0, "forward_pe": 10.0, "peg": 2.0})
        self.assertEqual(v["target_pe"], 18.5)            # g = 10/2 = 5 -> 8.5 + 10
        self.assertAlmostEqual(v["fair_price"], 18.5)
        self.assertAlmostEqual(v["buy_below"], 18.5 * 0.75)
        v = av.us.buy_below_price({"price": 10.0, "pe": 10.0, "peg": 0.1})
        self.assertEqual(v["target_pe"], 8.5 + 2 * ar.GRAHAM_MAX_GROWTH)
        v = av.us.buy_below_price({"price": 10.0, "pe": 10.0})
        self.assertEqual(v["target_pe"], 8.5)

    def test_mf_only_ignores_sector_strength(self):
        av = ar.build_planner({}, {"ranking": "mf"}, tag="t3")
        rows = [{"ticker": "A", "pe": 8.0, "roic_pct": 20.0, "sector": "X"},
                {"ticker": "B", "pe": 8.0, "roic_pct": 20.0, "sector": "Y"}]
        strength = {"X": {"median_sma200_pct": 10, "breadth_pct": 50},
                    "Y": {"median_sma200_pct": -10, "breadth_pct": 50}}
        self.assertTrue(all(r["sector_median_sma200_pct"] is None
                            for r in av.us.rank(rows, strength)))

    def test_ev_ebitda_ranking_uses_ebitda_yield(self):
        av = ar.build_planner({}, {"ranking": "ev_ebitda_trend"}, tag="t4")
        rows = [{"ticker": "A", "pe": 6.0, "ev_ebitda": 12.0, "roic_pct": 20.0},
                {"ticker": "B", "pe": 12.0, "ev_ebitda": 4.0, "roic_pct": 20.0}]
        ranked = av.us.rank(rows)
        self.assertEqual(ranked[0]["ticker"], "B")
        self.assertAlmostEqual(ranked[0]["earnings_yield"], 25.0)


class TestRetestChoices(unittest.TestCase):
    """2026-12-18: the REIT track and the estimate-cut block on new buys, added to the lab."""

    def test_estimate_gate_is_patched_into_the_new_buy_loop_only(self):
        av = ar.build_planner({}, {"new_buys": "estimate_gate"}, tag="t5")
        self.assertTrue(callable(av._lab_new_gate))
        base = {"price": 10.0, "forward_pe": 5.0}             # implied forward EPS 2.0
        self.assertTrue(av._lab_new_gate({"price": 10.0, "forward_pe": 6.0}, base))
        self.assertFalse(av._lab_new_gate({"price": 10.0, "forward_pe": 5.2}, base))
        self.assertFalse(hasattr(agent_value, "_lab_new_gate"))

    def test_reit_track_values_screens_and_caps_reits(self):
        av = ar.build_planner({}, {"reits": "track14"}, tag="t6")
        reit = {"ticker": "R", "industry": "REIT - Industrial", "price": 20.0,
                "ev_ebitda": 10.0, "market_cap": 1e9, "pb": 1.0, "debt_eq": 0.5,
                "profit_margin_pct": 20.0, "avg_volume": 1e6}
        v = av.us.buy_below_price(reit)
        # debt 0.5e9, EBITDA 1.5e8, fair equity 14 x 1.5e8 - 0.5e9 = 1.6e9 -> 32.00 a share
        self.assertAlmostEqual(v["fair_price"], 32.0)
        self.assertIn("debt", av.broken_gates(dict(reit, debt_eq=2.5)))
        mortgage = dict(reit, industry="REIT - Mortgage")
        self.assertFalse(ar.is_reit(mortgage))
        self.assertNotIn("Real Estate' else", open(agent_value.__file__).read())

    def test_reit_and_gate_choices_validate_and_reit_starts_with_ev_ebitda(self):
        dates = ["2026-10-%02d" % d for d in range(1, 32)] + \
                ["2026-11-%02d" % d for d in range(1, 31)]
        clean, errors = ar.validate({"formulas": {"reits": "track16"}}, dates, {})
        self.assertEqual(errors, [])
        self.assertEqual(clean["from"], ar.EV_EBITDA_FROM)
        clean, errors = ar.validate({"formulas": {"new_buys": "estimate_gate"}}, dates, {})
        self.assertEqual((errors, clean["from"]), ([], dates[0]))
        self.assertIn("new buys: estimate cut also blocks new positions",
                      ar.describe(clean, {}))

    def test_analyst_blocked_until_the_retest(self):
        decisions = [{"rule": "entries: REIT track (equity REITs outside the Magic Formula)",
                      "status": "tested", "retest": "2027-01-15"},
                     {"rule": "entries: estimate-cut flag also blocks new positions",
                      "status": "tested", "retest": "2027-01-15"}]
        for f in ({"reits": "track14"}, {"new_buys": "estimate_gate"}):
            self.assertIn("2027-01-15", ar.blocked_by({"formulas": f}, decisions, "2026-12-18"))
            self.assertEqual(ar.blocked_by({"formulas": f}, decisions, "2027-01-15"), "")


class TestGapChoices(unittest.TestCase):
    """2026-12-23: the trend and quality checks on new positions, lab choices only."""
    GOOD = {"roa_pct": 8.0, "eps_this_y_pct": 5.0, "curr_ratio": 2.0, "lt_debt_eq": 0.2,
            "oper_margin_pct": 15.0, "sma200_pct": -5.0, "price": 10.0}

    def test_quality_score_counts_passes_and_missing_numbers_pass(self):
        self.assertEqual(ar.quality_score(self.GOOD), 5)
        self.assertEqual(ar.quality_score(dict(self.GOOD, roa_pct=2.0, lt_debt_eq=1.0)), 3)
        self.assertEqual(ar.quality_score({"roa_pct": 1.0}), 4)

    def test_trend_gate_skips_names_far_under_their_200_day_average(self):
        av = ar.build_planner({}, {"trend": "sma200_20"}, tag="t8")
        self.assertFalse(av._lab_new_gate(self.GOOD, None))
        self.assertFalse(av._lab_new_gate(dict(self.GOOD, sma200_pct=-15.0), None))
        self.assertTrue(av._lab_new_gate(dict(self.GOOD, sma200_pct=-25.0), None))
        self.assertFalse(av._lab_new_gate(dict(self.GOOD, sma200_pct=None), None))
        av10 = ar.build_planner({}, {"trend": "sma200_10"}, tag="t9")
        self.assertTrue(av10._lab_new_gate(dict(self.GOOD, sma200_pct=-15.0), None))

    def test_quality_gate_and_both_together(self):
        av = ar.build_planner({}, {"quality": "q4"}, tag="t10")
        self.assertFalse(av._lab_new_gate(dict(self.GOOD, roa_pct=2.0), None))
        self.assertTrue(av._lab_new_gate(dict(self.GOOD, roa_pct=2.0, curr_ratio=1.0), None))
        both = ar.build_planner({}, {"quality": "q3", "trend": "sma200_10"}, tag="t11")
        self.assertTrue(both._lab_new_gate(dict(self.GOOD, sma200_pct=-12.0), None))
        self.assertFalse(both._lab_new_gate(dict(self.GOOD, roa_pct=2.0, curr_ratio=1.0), None))
        self.assertFalse(hasattr(agent_value, "_lab_new_gate"))

    def test_live_planner_has_no_gate_and_choices_validate(self):
        self.assertFalse(hasattr(ar.build_planner({}, {}, tag="t12"), "_lab_new_gate"))
        clean, errors = ar.validate({"formulas": {"trend": "sma200_10", "quality": "q4"}},
                                    DATES, {})
        self.assertEqual(errors, [])
        text = ar.describe(clean, {})
        self.assertIn("200-day average", text)
        self.assertIn("quality checks", text)


class TestValidate(unittest.TestCase):
    LIVE = {"target_pe": 12.5, "slots": 25, "margin_pct": 25.0}

    def test_accepts_known_options_and_drops_live_values(self):
        clean, errors = ar.validate({"settings": {"target_pe": "14", "slots": 25},
                                     "formulas": {"ranking": "mf",
                                                  "fair_value": "min_eps_pe"}},
                                    DATES, self.LIVE)
        self.assertEqual(errors, [])
        self.assertEqual(clean["settings"], {"target_pe": 14.0})
        self.assertEqual(clean["formulas"], {"ranking": "mf"})
        self.assertEqual((clean["from"], clean["to"]), (DATES[0], DATES[-1]))
        self.assertEqual(clean["source"], "owner")

    def test_rejects_unknown_and_out_of_range(self):
        _, errors = ar.validate({"settings": {"target_pe": 99, "slots": 7.5, "bogus": 1,
                                              "margin_pct": "abc"},
                                 "formulas": {"ranking": "rm -rf"}, "extra": 1},
                                DATES, self.LIVE)
        text = " ".join(errors)
        for bit in ("Target P/E must be", "whole number", "unknown setting bogus",
                    "not a number", "unknown formula", "unknown fields"):
            self.assertIn(bit, text)

    def test_nothing_changed_is_an_error(self):
        _, errors = ar.validate({"settings": {"target_pe": 12.5}}, DATES, self.LIVE)
        self.assertEqual(errors, ["nothing differs from the live settings"])

    def test_too_few_snapshots(self):
        _, errors = ar.validate({"settings": {"target_pe": 14}, "from": DATES[-5]},
                                DATES, self.LIVE)
        self.assertIn("only 5 snapshots", errors[0])

    def test_ev_ebitda_starts_when_the_field_does(self):
        dates = ["2026-10-%02d" % d for d in range(1, 32)] + \
                ["2026-11-%02d" % d for d in range(1, 31)]
        clean, errors = ar.validate({"formulas": {"ranking": "ev_ebitda_trend"}}, dates, {})
        self.assertEqual(errors, [])
        self.assertEqual(clean["from"], ar.EV_EBITDA_FROM)

    def test_describe(self):
        self.assertEqual(ar.describe({"settings": {"target_pe": 14},
                                      "formulas": {"ranking": "mf"}}, self.LIVE),
                         "Target P/E 12.5 → 14; ranking: Magic Formula only")


class TestBlockedBy(unittest.TestCase):
    DEC = [{"rule": "new_position_rank_limit: widen from 100 to 150", "status": "declined",
            "decided_on": "2026-11-02"},
           {"rule": "entries: estimate-cut flag also blocks new positions", "status": "tested",
            "retest": "2026-12-15"},
           {"rule": "rank: EBITDA/EV in place of earnings yield", "status": "tested"}]

    def test_declined_blocks(self):
        self.assertIn("declined", ar.blocked_by({"settings": {"rank_limit": 150}},
                                                self.DEC, "2026-12-04"))

    def test_tested_blocks_until_the_retest_date(self):
        req = {"settings": {"estimate_cut_pct": 5}}
        self.assertIn("2026-12-15", ar.blocked_by(req, self.DEC, "2026-12-04"))
        self.assertEqual(ar.blocked_by(req, self.DEC, "2026-12-15"), "")

    def test_target_pe_record_blocks_until_retest(self):
        dec = [{"rule": "target_pe: 12.5 vs 11, 13, 13.5, 14", "status": "tested",
                "retest": "2027-01-15"}]
        self.assertIn("2027-01-15", ar.blocked_by({"settings": {"target_pe": 13}}, dec,
                                                  "2026-12-11"))

    def test_tested_without_a_date_and_unmatched_settings_pass(self):
        self.assertEqual(ar.blocked_by({"formulas": {"ranking": "ev_ebitda_trend"}},
                                       self.DEC, "2026-12-04"), "")
        self.assertEqual(ar.blocked_by({"settings": {"target_pe": 14}}, self.DEC,
                                       "2026-12-04"), "")


class TestQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lab = self.tmp.name
        with gzip.open(os.path.join(self.lab, ar.HISTORY_FILE), "wt") as fh:
            json.dump({d: [] for d in DATES}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def _q(self, req, **kw):
        return ar.enqueue(req, self.lab, snaps_dates=DATES, today="2026-12-04", **kw)

    def test_queue_writes_and_caps(self):
        for i in range(ar.MAX_QUEUED):
            rid, errors = self._q({"settings": {"target_pe": 13 + i}})
            self.assertTrue(rid, errors)
        self.assertEqual(len(ar.queued(self.lab)), ar.MAX_QUEUED)
        rid, errors = self._q({"settings": {"target_pe": 20}})
        self.assertIsNone(rid)
        self.assertIn("queue is full", errors[0])

    def test_invalid_requests_are_not_queued_or_logged(self):
        rid, errors = self._q({"settings": {"target_pe": 1000}})
        self.assertIsNone(rid)
        self.assertEqual(ar.queued(self.lab), [])
        self.assertEqual(ar.read_log(self.lab), [])

    def test_analyst_weekly_limit_and_block_are_logged(self):
        a = {"source": "analyst"}
        self.assertTrue(self._q(dict(a, settings={"target_pe": 13}))[0])
        self.assertTrue(self._q(dict(a, settings={"target_pe": 14}))[0])
        rid, errors = self._q(dict(a, settings={"target_pe": 15}))
        self.assertIsNone(rid)
        self.assertIn("this week are used", errors[0])
        rid, errors = self._q(dict(a, settings={"rank_limit": 150}),
                              decisions=TestBlockedBy.DEC)
        self.assertIsNone(rid)
        self.assertEqual([e["status"] for e in ar.read_log(self.lab)], ["blocked", "blocked"])

    def test_owner_is_never_limited_by_decisions(self):
        rid, _ = self._q({"settings": {"rank_limit": 150}}, decisions=TestBlockedBy.DEC)
        self.assertTrue(rid)

    def test_run_queue_records_results_and_failures(self):
        rid, _ = self._q({"settings": {"target_pe": 14}, "label": "pe14"})
        calls = []

        def fake_run(req, snaps, lab_dir):
            calls.append(req["id"])
            if len(calls) == 2:
                raise RuntimeError("boom")
            return {"change": "x", "verdict": "better", "diff_pts": 2.0,
                    "live": {"return_pct": 1.0}, "variant": {"return_pct": 3.0}}
        rid2, _ = self._q({"settings": {"target_pe": 15}})
        orig_run, orig_load = ar.run_request, ar.load_snapshots
        ar.run_request, ar.load_snapshots = fake_run, lambda *a: []
        try:
            self.assertEqual(ar.run_queue(self.lab, self.lab), 2)
        finally:
            ar.run_request, ar.load_snapshots = orig_run, orig_load
        log = ar.read_log(self.lab)
        self.assertEqual([(e["id"], e["status"]) for e in log],
                         [(rid, "done"), (rid2, "failed")])
        self.assertEqual(log[0]["variant_return_pct"], 3.0)
        self.assertIn("boom", log[1]["error"])
        self.assertEqual(ar.queued(self.lab), [])
        self.assertTrue(os.path.exists(os.path.join(self.lab, "results", rid + ".json")))

    def test_snapshot_dates_merge_history_and_captures(self):
        d = tempfile.mkdtemp(dir=self.lab)
        open(os.path.join(d, "universe_2026-11-02.json.gz"), "w").close()
        self.assertEqual(ar.snapshot_dates(d, self.lab), DATES + ["2026-11-02"])


if __name__ == "__main__":
    unittest.main()
