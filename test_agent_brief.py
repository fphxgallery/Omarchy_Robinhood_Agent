import unittest
from unittest import mock

import agent_brief as ab
import agent_value as av


def _row(t, rank, sector, industry, price=10.0):
    return {"ticker": t, "rank_position": rank, "sector": sector, "industry": industry,
            "price": price}


class TestLedger(unittest.TestCase):
    def test_todays_fills_count_before_the_report_writes_them(self):
        import json, os, tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "2026-11-03"))
        with open(os.path.join(d, "fills_ledger.json"), "w") as fh:
            json.dump({"old": {"id": "old", "symbol": "ABC", "side": "buy", "state": "filled"}}, fh)
        sell = {"id": "s1", "symbol": "EVER", "side": "sell", "state": "filled",
                "placed_agent": "agentic", "last_transaction_at": "2026-11-03T16:14:27Z"}
        with open(os.path.join(d, "2026-11-03", "fills_2026-11-03.json"), "w") as fh:
            json.dump({"data": {"orders": [sell, dict(sell, id="c1", state="cancelled")]}}, fh)
        ledger = ab._ledger(d, "2026-11-03")
        self.assertEqual(sorted(ledger), ["old", "s1"])
        self.assertEqual(av.recent_sales_from({"data": {"orders": list(ledger.values())}}, {},
                                              "2026-11-03"), {"EVER": "2026-11-03"})
        with open(os.path.join(d, "fills_ledger.json")) as fh:
            self.assertEqual(list(json.load(fh)), ["old"])     # the ledger file is untouched


class TestCandidates(unittest.TestCase):
    def setUp(self):
        self.rows = [_row("AAA", 1, "Energy", "Oil & Gas E&P"),
                     _row("BBB", 2, "Energy", "Oil & Gas Midstream"),
                     _row("CCC", 3, "Financial", "Banks - Regional"),
                     _row("DDD", 4, "Financial", "Banks - Regional"),
                     _row("EEE", 5, "Utilities", "Utilities - Regulated Gas")]
        val = {"buy_below": 12.0, "fair_price": 16.0, "actionable": True}
        self.p = [mock.patch.object(av, "_ranked_candidates", lambda rows, asof: rows),
                  mock.patch.object(av, "_valuation", lambda r: val),
                  mock.patch.object(av, "broken_gates", lambda r: set())]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_states_blockers_and_moves(self):
        plan = {"positions": [{"ticker": "AAA"}, {"ticker": "CCC"}],
                "open_buys": [{"ticker": "BBB"}]}
        prior = [_row("DDD", 1, "Financial", "Banks - Regional"),
                 _row("EEE", 9, "Utilities", "x")]
        out = {c["ticker"]: c for c in ab.candidates(self.rows, "d", plan, {"EEE": "2026-10-01"},
                                                     limit=100, prior_rows=prior,
                                                     prior_asof="p")}
        self.assertEqual(out["AAA"]["state"], "held")
        self.assertEqual(out["BBB"]["state"], "buying")
        self.assertEqual((out["DDD"]["status"], out["DDD"]["blocked_by"]),
                         ("industry held", ["CCC"]))
        self.assertEqual(out["EEE"]["blocked_by"], ["sold 2026-10-01"])
        self.assertEqual(out["DDD"]["prior_rank"], 1)
        self.assertIsNone(out["AAA"]["prior_rank"])


class TestCandidateCountry(unittest.TestCase):
    """2026-11-09: whether SKHY was open behind VISN's sale was unreadable."""

    def test_country_and_em_room(self):
        rows = [dict(_row("KR1", 1, "Technology", "Semis"), country="Brazil"),
                dict(_row("KR2", 2, "Technology", "Software"), country="Brazil"),
                dict(_row("US1", 3, "Technology", "Hardware"), country="USA")]
        val = {"buy_below": 12.0, "fair_price": 16.0, "actionable": True}
        with mock.patch.object(av, "_ranked_candidates", lambda r, a: r), \
                mock.patch.object(av, "_valuation", lambda r: val), \
                mock.patch.object(av, "broken_gates", lambda r: set()):
            out = {c["ticker"]: c for c in ab.candidates(rows, "d", {"positions": [{"ticker": "KR1"}]},
                                                         {}, limit=100)}
        self.assertEqual((out["KR2"]["country"], out["KR2"]["emerging_market"]),
                         ("Brazil", True))
        self.assertEqual(out["KR2"]["em_room"]["em_in_sector"], ["KR1"])
        self.assertEqual(out["KR2"]["em_room"]["em_held"], 1)
        self.assertEqual(out["KR2"]["status"], "emerging-market limit")
        self.assertIsNone(out["US1"]["em_room"])
        self.assertIn("country", ab.HOLDING_FIELDS)


class TestSectorTrend(unittest.TestCase):
    def _rows(self, tech, energy):
        return ([{"ticker": "T%d" % i, "sector": "Technology", "sma200_pct": tech}
                 for i in range(20)]
                + [{"ticker": "E%d" % i, "sector": "Energy", "sma200_pct": energy}
                   for i in range(20)])

    def test_ranked_with_changes_since_the_prior_snapshot(self):
        t = ab.sector_trend(self._rows(7.0, 3.0), self._rows(5.0, 6.0))
        self.assertEqual([r["sector"] for r in t], ["Technology", "Energy"])
        self.assertEqual(t[0]["median_change_pts"], 2.0)
        self.assertEqual(t[0]["rank_prior"], 2)
        self.assertEqual(t[1]["share_above_200d_pct"], 100.0)

    def test_no_prior_snapshot(self):
        t = ab.sector_trend(self._rows(1.0, 2.0), [])
        self.assertIsNone(t[0]["median_change_pts"])
        self.assertIsNone(t[0]["rank_prior"])


class TestOwnerAnswers(unittest.TestCase):
    def test_recent_answers_newest_first(self):
        import json, os, tempfile
        d = tempfile.mkdtemp()
        with open(os.path.join(d, ab.ANSWERS), "w") as fh:
            for a in ({"asked": "2026-08-01", "question": "old", "answered": "2026-08-01"},
                      {"asked": "2026-10-12", "question": "q1", "answered": "2026-10-12"},
                      {"asked": "2026-10-13", "question": "q2", "answered": "2026-10-13"}):
                fh.write(json.dumps(a) + "\n")
            fh.write("not json\n")
        got = ab.owner_answers(d, "2026-10-13")
        self.assertEqual([a["question"] for a in got], ["q2", "q1"])
        self.assertEqual(ab.owner_answers(tempfile.mkdtemp(), "2026-10-13"), [])


class TestWeights(unittest.TestCase):
    def test_holding_value_and_share_of_slot(self):
        w = ab.weight({"shares": 28, "price": 23.14, "target_total": 631.84})
        self.assertEqual(w["value"], 647.92)
        self.assertEqual(w["pct_of_slot"], 102.5)
        self.assertEqual(w["trim_at_value"], round(631.84 * (1 + av.TRIM_OVER_PCT / 100), 2))
        self.assertEqual(ab.weight({"shares": 1, "price": None, "target_total": 5}), {})
        self.assertEqual(ab.weight({"shares": 1, "price": 2, "target_total": 0}), {})

    def test_cash_against_its_target(self):
        a = ab.account({"account_value": 16627.29, "cash": 3004.72, "spendable": 2169.85,
                        "slot": 631.84})
        self.assertEqual(a["cash_pct"], 18.1)
        self.assertEqual(a["cash_target"], round(16627.29 * av.CASH_TARGET_PCT / 100, 2))
        self.assertAlmostEqual(a["cash_over_target"], 3004.72 - a["cash_target"], places=1)
        self.assertNotIn("cash_pct", ab.account({"account_value": None, "cash": 1}))


class TestPendingBuys(unittest.TestCase):
    def test_new_names_waiting_get_holding_detail(self):
        plan = {"positions": [{"ticker": "TNK"}],
                "open_buys": [{"ticker": "PARR", "shares": 5, "price": 88.67},
                              {"ticker": "TNK", "shares": 1, "price": 100.0}],
                "items": [{"action": "place_buy", "ticker": "GPOR", "shares": 3,
                           "limit_price": 165.59}]}
        by = {"PARR": {"ticker": "PARR", "price": 88.0, "pe": 8.0, "forward_pe": 9.0,
                       "sector": "Energy", "industry": "Oil & Gas Refining & Marketing"},
              "GPOR": {"ticker": "GPOR", "price": 165.0, "pe": 10.0, "forward_pe": 11.0}}
        prior = {"PARR": {"forward_pe": 8.5}}
        got = {p["ticker"]: p for p in ab.pending_buys(plan, by, prior)}
        self.assertEqual(sorted(got), ["GPOR", "PARR"])            # TNK is a top-up
        self.assertEqual(got["PARR"]["placed"], "earlier run")
        self.assertEqual(got["GPOR"]["placed"], "today")
        self.assertEqual(got["PARR"]["snapshot"]["forward_pe"], 9.0)
        self.assertEqual(got["PARR"]["changed_since_prior_snapshot"], {"forward_pe": [8.5, 9.0]})


class TestScreenStatus(unittest.TestCase):
    ROW = {"ticker": "PARR", "pe": 4.5, "forward_pe": 5.0, "debt_eq": 0.4, "roe_pct": 20.0,
           "profit_margin_pct": 8.0, "market_cap": 2e9, "avg_volume": 1e6,
           "earnings_date": "Nov 05/a"}

    def test_reasons(self):
        self.assertEqual(ab.screen_status(dict(self.ROW, pe=9.0), "2026-10-23", {"PARR": 7}),
                         "rank #7")
        self.assertEqual(ab.screen_status(self.ROW, "2026-10-23", {}),
                         "unranked: P/E 4.5 under the 5 floor")
        self.assertIn("forward P/E", ab.screen_status(dict(self.ROW, pe=9.0, forward_pe=20.0),
                                                      "2026-10-23", {}))
        self.assertIn("tradability", ab.screen_status(dict(self.ROW, pe=9.0,
                                                           earnings_date="Oct 24/b"),
                                                      "2026-10-23", {}))
        self.assertIn("outside the universe",
                      ab.screen_status(dict(self.ROW, outside_universe=True), "x", {}))
        self.assertEqual(ab.screen_status({}, "x", {}), "not in the snapshot")

    def test_earnings_date_note(self):
        self.assertIn("90 days back",
                      ab.earnings_date_note({"earnings_date": "Jul 29/a"}, "2026-10-27"))
        self.assertIsNone(ab.earnings_date_note({"earnings_date": "Aug 20/a"}, "2026-10-27"))
        self.assertIsNone(ab.earnings_date_note({"earnings_date": "Nov 11/b"}, "2026-10-27"))
        self.assertIsNone(ab.earnings_date_note({}, "2026-10-27"))


if __name__ == "__main__":
    unittest.main()


class TestRuleState(unittest.TestCase):
    def test_only_rules_in_play_are_passed(self):
        plan = {"positions": [{"ticker": "BVN", "shares": 19, "exit_price": 50.84,
                               "days_to_earnings": -25, "lower_count": 2, "lower_needed": 3,
                               "report_wait": False, "deal_offer": None}]}
        h = ab.holdings(plan, {"BVN": {"ticker": "BVN", "price": 27.08}}, {})[0]
        self.assertEqual(h["rule_state"], {"exit_price": 50.84, "days_to_earnings": -25,
                                           "lower_count": 2, "lower_needed": 3})

    def test_zero_count_is_kept(self):
        plan = {"positions": [{"ticker": "X", "shares": 1, "lower_count": 0, "lower_needed": 3}]}
        h = ab.holdings(plan, {}, {})[0]
        self.assertEqual(h["rule_state"]["lower_count"], 0)


class TestTodayInHistory(unittest.TestCase):
    """The analyst runs before the report records today's row; the briefing adds it."""

    def _build(self, with_bench=True):
        import json, os, tempfile
        import agent_filings as af
        d = tempfile.mkdtemp()
        runs, snaps = os.path.join(d, "runs"), os.path.join(d, "snaps")
        os.makedirs(os.path.join(runs, "2026-11-20")); os.makedirs(snaps)
        hist = [{"date": "2026-11-19", "account_value": 1000.0, "flow": 0.0,
                 "bench": {"SPY": 500.0, "IWN": 100.0}}]
        with open(os.path.join(runs, "history.jsonl"), "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in hist) + "\n")
        plan = {"generated_for": "2026-11-20", "snapshot": "2026-11-20",
                "account_value": 990.0, "cash": 990.0, "positions": [], "items": []}
        pp = os.path.join(runs, "2026-11-20", "plan_2026-11-20.json")
        json.dump(plan, open(pp, "w"))
        if with_bench:
            q = {"data": {"results": [
                {"close": {"symbol": "SPY", "price": 505.0, "date": "2026-11-20"}},
                {"close": {"symbol": "IWN", "price": 99.0, "date": "2026-11-20"}}]}}
            json.dump(q, open(os.path.join(runs, "2026-11-20", "benchmarks_2026-11-20.json"),
                              "w"))
        with mock.patch.object(af, "load_deals", return_value={}):
            return ab.build(pp, runs, snaps, os.path.join(d, "state.json"), weekly=True)

    def test_performance_runs_to_today(self):
        b = self._build()
        self.assertEqual(b["performance"]["end"], "2026-11-20")
        self.assertEqual(b["performance"]["pct"], {"Book": -1.0, "SPY": 1.0, "IWN": -1.0})
        self.assertEqual(b["history"][-1]["date"], "2026-11-20")

    def test_without_closes_today_is_listed_but_not_in_performance(self):
        b = self._build(with_bench=False)
        self.assertEqual(b["history"][-1]["date"], "2026-11-20")
        self.assertEqual(b["performance"], {})
