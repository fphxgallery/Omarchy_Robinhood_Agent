#!/usr/bin/env python3
"""Tests for the snapshot-backed value screen (universe_source + universe_screen).

The cases that matter are the ones where a silent wrong answer is possible: the schema-1
ticker defect renames companies rather than dropping them, and the two snapshot formats
disagree about whether "19.53" means 19.53% or 1953%.
"""

import json
import os
import tempfile
import unittest

import universe_source as src
import universe_screen as scr

# The 2026-08-14 snapshot the real-data tests run against. reports/ is gitignored, so a
# fresh clone lacks it; those tests skip rather than error.
FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "reports/snapshots/universe_2026-08-14.json.gz")


def _row(ticker="AAA", pe=10.0, fwd=10.0, de=0.5, roe=20.0, margin=10.0,
         cap=1e9, roic=15.0, vol=1e6, earnings="Dec 15/a", country="USA",
         sector="Financial", industry="Insurance", asof="2026-08-14"):
    r = {f: None for f in src.CANONICAL_FIELDS}
    r.update(ticker=ticker, pe=pe, forward_pe=fwd, debt_eq=de, roe_pct=roe,
             profit_margin_pct=margin, market_cap=cap, roic_pct=roic, avg_volume=vol,
             earnings_date=earnings, country=country, sector=sector, industry=industry,
             asof=asof, company=ticker + " Inc")
    return r


def _universe(n=600, **kw):
    """A population large enough to clear MIN_UNIVERSE_ROWS, all passing by default."""
    return [_row(ticker="T%03d" % i, **kw) for i in range(n)]


def _prow(ticker, price=100.0, **kw):
    """A passing row that also carries a price, for the valuation paths."""
    r = _row(ticker=ticker, **kw)
    r["price"] = price
    return r


# Snapshot dates used by the multi-snapshot tests. Deliberately older than the freshness
# limit, so every call must pass enforce_freshness=False and the guard is never the thing
# accidentally under test.
_DATES = ["2026-08-24", "2026-08-25", "2026-08-26", "2026-08-27"]


def _filler(n=600):
    """Passing but mediocre names, so a series clears MIN_UNIVERSE_ROWS and MIN_SURVIVORS.

    They rank worse than the subject on BOTH magic dimensions (higher P/E, lower ROIC), so
    add_top=1 adds only the name a test is actually about.
    """
    return [_prow("F%03d" % i, pe=15.0, fwd=15.0, roic=11.0, roe=12.0, margin=6.0)
            for i in range(n)]


def _series(make_row, dates=None):
    """[(asof, rows), ...] with filler plus one subject row per snapshot."""
    return [(d, _filler() + [make_row(d)]) for d in (dates or _DATES)]


class TestScalarParsing(unittest.TestCase):
    def test_big_suffixes(self):
        self.assertEqual(src._big("43.37B"), 43.37e9)
        self.assertEqual(src._big("2.26M"), 2.26e6)
        self.assertEqual(src._big("100K"), 1e5)
        self.assertEqual(src._big(1234.0), 1234.0)

    def test_absent_markers(self):
        for v in (None, "", "-", "  "):
            self.assertIsNone(src._num(v))
            self.assertIsNone(src._big(v))
            self.assertIsNone(src._pct_from_string(v))

    def test_the_two_percent_conventions_do_not_get_confused(self):
        # n8n stores strings with a % sign; capture.py stores fractions.
        self.assertAlmostEqual(src._pct_from_string("19.53%"), 19.53)
        self.assertAlmostEqual(src._pct_from_fraction(0.1953), 19.53)
        # Negative percents occur on 52W High and Change.
        self.assertAlmostEqual(src._pct_from_string("-6.22%"), -6.22)
        self.assertAlmostEqual(src._pct_from_fraction(-0.0622), -6.22)

    def test_capture_roic_stayed_a_string_and_is_not_multiplied(self):
        # capture.py left ROIC as "13.90%" while every other percent became a fraction.
        # Treating it as a fraction would report 1390%.
        self.assertAlmostEqual(src._pct_from_fraction("13.90%"), 13.90)


class TestSchemaOneTickerDefect(unittest.TestCase):
    def test_schema_1_prefix_is_stripped(self):
        # Agilent was stored as "AA" under schema 1. "AA" is Alcoa: leaving it renames the
        # company to a different real company rather than failing.
        self.assertEqual(src._real_ticker("AA", '{"schema":1}'), "A")

    def test_schema_2_is_left_alone(self):
        self.assertEqual(src._real_ticker("A", '{"schema":2}'), "A")

    def test_absent_or_unparseable_meta_is_treated_as_legacy(self):
        for meta in (None, "", "not json", "{}"):
            self.assertEqual(src._real_ticker("AA", meta), "A")

    def test_dict_meta_accepted(self):
        self.assertEqual(src._real_ticker("A", {"schema": 2}), "A")


class TestDaysToEarnings(unittest.TestCase):
    def test_same_year(self):
        self.assertEqual(scr.days_to_earnings("Aug 26/a", "2026-08-14"), 12)

    def test_before(self):
        self.assertEqual(scr.days_to_earnings("Aug 04/b", "2026-08-14"), -10)

    def test_year_wraps_forward(self):
        # Finviz omits the year; a January print seen in December is next year, not 11
        # months ago.
        self.assertEqual(scr.days_to_earnings("Jan 05/a", "2026-12-28"), 8)

    def test_year_wraps_back(self):
        self.assertEqual(scr.days_to_earnings("Dec 28/a", "2027-01-05"), -8)

    def test_over_180_days_back_is_still_read(self):
        """CEPU, 2026-11-10: 'May 12/a' at 182 days back returned None and lost its note."""
        self.assertEqual(scr.days_to_earnings("May 12/a", "2026-11-10"), -182)

    def test_unparseable(self):
        for v in (None, "", "-", "Foo 30", "tomorrow"):
            self.assertIsNone(scr.days_to_earnings(v, "2026-08-14"))


class TestGates(unittest.TestCase):
    def _reject_reason(self, **kw):
        rows = _universe(500) + [_row(ticker="ZZZ", **kw)]
        res = scr.screen(rows, "2026-08-14", enforce_freshness=False)
        self.assertNotIn("ZZZ", [c["ticker"] for c in res["candidates"]])
        return res["reject_counts"]

    def test_a_clean_name_passes(self):
        res = scr.screen(_universe(600), "2026-08-14", enforce_freshness=False)
        self.assertEqual(len(res["candidates"]), 600)

    def test_pe_floor_and_ceiling(self):
        self.assertEqual(self._reject_reason(pe=4.9, fwd=4.9)["pe"], 1)
        self.assertEqual(self._reject_reason(pe=20.1, fwd=20.1)["pe"], 1)

    def test_forward_pe_above_the_ratio_is_rejected(self):
        # The shrinking-earnings gate: cheap on trailing, not cheap on what will recur.
        # Expressed as a multiple of the constant, not the literal 1.5 it used to be, so
        # that moving the threshold retunes the fixture instead of breaking the test. A
        # test that hardcodes the number it is guarding tests the number, not the gate.
        just_over = 10.0 * scr.MAX_FWD_PE_RATIO + 0.1
        self.assertEqual(self._reject_reason(pe=10.0, fwd=just_over)["fwd_pe"], 1)

    def test_forward_pe_at_exactly_the_ratio_passes(self):
        # The boundary is inclusive, and that is load-bearing: Mercury General sat at
        # 1.5017-1.5048 for ten straight snapshots against a 1.5 ceiling, failing on
        # rounding noise rather than on any change in the business.
        rows = _universe(500) + [_row(ticker="ZZZ", pe=10.0,
                                      fwd=10.0 * scr.MAX_FWD_PE_RATIO)]
        res = scr.screen(rows, "2026-08-14", enforce_freshness=False)
        self.assertIn("ZZZ", [c["ticker"] for c in res["candidates"]])

    def test_the_ratio_still_catches_real_shrinkage(self):
        # Guards against loosening the gate into uselessness. These are the measured
        # ratios of three names actually held on 2026-09-01; every one must still fail.
        for pe, fwd, name in ((5.01, 14.39, "STNG"), (7.16, 15.07, "PAA"),
                              (6.63, 11.85, "KMT")):
            with self.subTest(name):
                self.assertEqual(self._reject_reason(pe=pe, fwd=fwd)["fwd_pe"], 1)

    def test_missing_forward_pe_is_rejected_by_default(self):
        self.assertEqual(self._reject_reason(fwd=None)["no_fwd_pe"], 1)

    def test_other_gates(self):
        self.assertEqual(self._reject_reason(de=1.01)["debt"], 1)
        self.assertEqual(self._reject_reason(roe=9.9)["roe"], 1)
        self.assertEqual(self._reject_reason(margin=4.9)["margin"], 1)
        self.assertEqual(self._reject_reason(cap=299e6)["cap"], 1)
        self.assertEqual(self._reject_reason(vol=99_999)["vol"], 1)

    def test_incomplete_rows_are_counted_not_passed(self):
        self.assertEqual(self._reject_reason(roe=None)["incomplete"], 1)

    def test_no_earnings_blackout(self):
        # removed 2026-10-28: a name reporting tomorrow is screened like any other
        rows = _universe(500) + [_row(ticker="ZZZ", earnings="Aug 15/a")]
        res = scr.screen(rows, "2026-08-14", enforce_freshness=False)
        zzz = [c for c in res["candidates"] if c["ticker"] == "ZZZ"]
        self.assertEqual(zzz[0]["days_to_earnings"], 1)
        self.assertNotIn("earnings", res["reject_counts"])


class TestInheritedVolumeGate(unittest.TestCase):
    def test_absent_volume_column_does_not_reject_the_universe(self):
        # capture.py snapshots carry no Avg Volume at all. Gating on a missing field would
        # reject every name for failing a test that was never run.
        rows = _universe(600, vol=None)
        res = scr.screen(rows, "2026-08-14", enforce_freshness=False)
        self.assertEqual(len(res["candidates"]), 600)
        self.assertEqual(res["reject_counts"]["vol"], 0)

    def test_the_inheritance_is_reported_not_silent(self):
        res = scr.screen(_universe(600, vol=None), "2026-08-14", enforce_freshness=False)
        self.assertTrue(res["inherited_gates"])
        self.assertIn("avg_volume", res["inherited_gates"][0])

    def test_present_volume_column_is_actually_gated(self):
        res = scr.screen(_universe(600), "2026-08-14", enforce_freshness=False)
        self.assertEqual(res["inherited_gates"], [])


class TestRefusals(unittest.TestCase):
    def test_stale_snapshot_refuses(self):
        with self.assertRaises(ValueError) as e:
            scr.screen(_universe(600), "2020-01-01")
        self.assertIn("days old", str(e.exception))

    def test_partial_universe_refuses(self):
        with self.assertRaises(ValueError) as e:
            scr.screen(_universe(499), "2026-08-14", enforce_freshness=False)
        self.assertIn("partial universe", str(e.exception))

    def test_too_few_survivors_refuses_with_the_histogram(self):
        rows = _universe(600, pe=50.0, fwd=50.0)
        with self.assertRaises(ValueError) as e:
            scr.screen(rows, "2026-08-14", enforce_freshness=False)
        msg = str(e.exception)
        self.assertIn("floor is", msg)
        self.assertIn('"pe": 600', msg)

    def test_missing_asof_refuses(self):
        with self.assertRaises(ValueError):
            scr.screen(_universe(600), "")


class TestMagicRank(unittest.TestCase):
    def test_cheap_and_high_quality_wins(self):
        rows = [_row(ticker="BEST", pe=6.0, fwd=6.0, roic=40.0),
                _row(ticker="MID", pe=10.0, fwd=10.0, roic=20.0),
                _row(ticker="WORST", pe=19.0, fwd=19.0, roic=11.0)]
        self.assertEqual([r["ticker"] for r in scr.rank(rows)], ["BEST", "MID", "WORST"])

    def test_quality_can_outrank_raw_cheapness(self):
        # The whole point of blending ROIC in: the cheapest name does not automatically win.
        rows = [_row(ticker="CHEAP", pe=5.5, fwd=5.5, roic=11.0),
                _row(ticker="GOOD", pe=9.0, fwd=9.0, roic=45.0),
                _row(ticker="FILLER", pe=9.5, fwd=9.5, roic=12.0)]
        self.assertEqual(scr.rank(rows)[0]["ticker"], "GOOD")

    def test_ties_share_a_rank_and_do_not_depend_on_input_order(self):
        a = [_row(ticker="X", pe=8.0, fwd=8.0, roic=20.0),
             _row(ticker="Y", pe=8.0, fwd=8.0, roic=20.0),
             _row(ticker="Z", pe=12.0, fwd=12.0, roic=15.0)]
        fwd = scr.rank(a)
        rev = scr.rank(list(reversed(a)))
        self.assertEqual({r["ticker"]: r["magic_rank"] for r in fwd},
                         {r["ticker"]: r["magic_rank"] for r in rev})
        by = {r["ticker"]: r["magic_rank"] for r in fwd}
        self.assertEqual(by["X"], by["Y"])

    def test_missing_roic_sorts_last_on_quality_rather_than_being_imputed(self):
        rows = [_row(ticker="KNOWN", pe=10.0, fwd=10.0, roic=12.0),
                _row(ticker="UNKNOWN", pe=6.0, fwd=6.0, roic=None)]
        ranked = {r["ticker"]: r["roic_rank"] for r in scr.rank(rows)}
        self.assertGreater(ranked["UNKNOWN"], ranked["KNOWN"])

    def test_earnings_yield_is_the_inverse_of_pe(self):
        r = scr.rank([_row(pe=8.0), _row(ticker="B", pe=16.0)])[0]
        self.assertAlmostEqual(r["earnings_yield"], 12.5)


class TestNoArticleCountScoring(unittest.TestCase):
    def test_nothing_in_the_output_scores_coverage(self):
        # The n8n workflow blended a Finviz article count into half of neglect_score.
        # Nothing here may reintroduce it under any name.
        res = scr.top_value(_universe(600), "2026-08-14", n=5, enforce_freshness=False)
        banned = ("neglect", "attention", "news_7d", "news_30d", "days_since_news")
        for row in res["top"]:
            for key in row:
                for b in banned:
                    self.assertNotIn(b, key.lower())

    def test_rank_depends_only_on_fundamentals(self):
        rows = [_row(ticker="A1", pe=7.0, fwd=7.0, roic=30.0),
                _row(ticker="B1", pe=11.0, fwd=11.0, roic=14.0)]
        base = [r["ticker"] for r in scr.rank(rows)]
        for r in rows:                       # attach coverage-ish noise
            r["news_30d"] = 99 if r["ticker"] == "A1" else 0
        self.assertEqual([r["ticker"] for r in scr.rank(rows)], base)


class TestTradabilityIsSeparable(unittest.TestCase):
    def test_excluded_country_removed_when_asked(self):
        rows = [_row(ticker="US1", country="USA"), _row(ticker="CN1", country="China")]
        kept = [r["ticker"] for r in scr.apply_tradability(rows)]
        self.assertIn("US1", kept)
        self.assertNotIn("CN1", kept)

    def test_research_path_can_see_untradable_names(self):
        rows = _universe(599) + [_row(ticker="CN1", country="China")]
        res = scr.top_value(rows, "2026-08-14", n=1000, tradable_only=False,
                            enforce_freshness=False)
        self.assertIn("CN1", [r["ticker"] for r in res["ranked"]])


class TestAgainstTheRealSnapshot(unittest.TestCase):
    """The one local universe capture that exists, read end to end."""

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(FIXTURE):
            raise unittest.SkipTest("%s is gitignored and not on this machine" % FIXTURE)
        cls.asof, cls.rows = src.load_local(FIXTURE)

    def test_it_loads_the_whole_file(self):
        self.assertEqual(self.asof, "2026-08-14")
        self.assertEqual(len(self.rows), 3431)

    def test_percents_landed_in_percent_units_not_fractions(self):
        roics = [r["roic_pct"] for r in self.rows if r["roic_pct"] is not None]
        self.assertGreater(len(roics), 3000)
        # A fraction bug would leave the whole column near 0.1 instead of near 10.
        mid = sorted(roics)[len(roics) // 2]
        self.assertGreater(mid, 1.0)
        self.assertLess(mid, 100.0)

    def test_finviz_really_does_report_absurd_roic_and_it_is_not_a_parse_bug(self):
        """PBT reads ROIC 9085.54%. That is Finviz's number, not a parsing artefact.

        A royalty trust holds almost no invested capital, so the denominator collapses and
        ROIC explodes. It matters because ROIC is half of magic_rank and the rank is
        ORDINAL: a name with an accounting artefact for a denominator takes the top quality
        rank outright, no matter how meaningless the ratio is. Greenblatt excludes financials
        and utilities for a related reason.

        No cap is applied. In this snapshot the exposure is latent — the P/E, forward-P/E,
        debt, ROE and margin gates remove every name over 100% ROIC before ranking (see
        below), so a threshold added now would be an unmeasured knob correcting nothing
        observed. This test exists to make the exposure explicit and to fail loudly if a
        future snapshot lets one of these names through to the ranking.
        """
        pbt = [r for r in self.rows if r["ticker"] == "PBT"][0]
        self.assertAlmostEqual(pbt["roic_pct"], 9085.54, places=2)

        res = scr.top_value(self.rows, self.asof, n=10_000, enforce_freshness=False)
        leaked = [(r["ticker"], r["roic"]) for r in res["ranked"]
                  if r.get("roic") is not None and r["roic"] > 100.0]
        self.assertEqual(leaked, [], "A name with an implausible ROIC reached the ranking. "
                                     "The gates no longer contain this; decide on a cap.")

    def test_it_screens_and_ranks_without_refusing(self):
        res = scr.top_value(self.rows, self.asof, n=15, enforce_freshness=False)
        self.assertEqual(len(res["top"]), 15)
        self.assertTrue(all(5.0 <= r["pe"] <= 20.0 for r in res["top"]))
        self.assertTrue(all(r["debt_eq"] <= 1.0 for r in res["top"]))

    def test_the_ranking_is_stable_under_input_shuffling(self):
        import random
        a = scr.top_value(self.rows, self.asof, n=15, enforce_freshness=False)
        shuffled = list(self.rows)
        random.Random(7).shuffle(shuffled)
        b = scr.top_value(shuffled, self.asof, n=15, enforce_freshness=False)
        self.assertEqual([r["ticker"] for r in a["top"]],
                         [r["ticker"] for r in b["top"]])


class TestDurability(unittest.TestCase):
    """The multi-snapshot record. Most of the work here is one distinction."""

    def test_absent_is_not_failed(self):
        """A capture gap must not read as the business failing.

        A name missing from a snapshot may have delisted, may have fallen under the capture's
        own cap or volume floor, or the capture may simply have been short that day. Counting
        any of those as a failure would punish a company for a scraping gap.
        """
        series = [(_DATES[0], [_prow("AAA")]), (_DATES[1], []),
                  (_DATES[2], [_prow("AAA")]), (_DATES[3], [_prow("AAA")])]
        d = scr.durability(series)["AAA"]
        self.assertEqual(d["present"], 3)
        self.assertEqual(d["streak"], 3, "the gap reset the streak")
        self.assertEqual(d["pass_rate"], 1.0, "pass_rate must be over PRESENT, not the window")

    def test_an_observed_failure_does_break_the_streak(self):
        series = [(_DATES[0], [_prow("BBB")]), (_DATES[1], [_prow("BBB")]),
                  (_DATES[2], [_prow("BBB", de=2.0)]), (_DATES[3], [_prow("BBB")])]
        d = scr.durability(series)["BBB"]
        self.assertEqual(d["streak"], 1)
        self.assertEqual(d["passed"], 3)

    def test_newly_passing_and_newly_failing(self):
        up = [(_DATES[0], [_prow("UP", pe=40.0, fwd=40.0)])] + \
             [(d, [_prow("UP")]) for d in _DATES[1:]]
        dn = [(d, [_prow("DN")]) for d in _DATES[:-1]] + \
             [(_DATES[-1], [_prow("DN", roe=2.0)])]
        self.assertTrue(scr.durability(up)["UP"]["newly_passing"])
        self.assertFalse(scr.durability(up)["UP"]["newly_failing"])
        self.assertTrue(scr.durability(dn)["DN"]["newly_failing"])
        self.assertFalse(scr.durability(dn)["DN"]["newly_passing"])

    def test_drift_is_directional_on_the_real_agilent_move(self):
        """Checked against actual rows before the metric was written.

        Agilent between the 2026-08-14 and 2026-08-31 captures: ROIC 13.90 -> 13.08, ROE
        21.33 -> 20.97, D/E 0.47 -> 0.54. Real, directional, and not noise around a constant,
        which is what makes drift worth reporting at all.
        """
        series = [(_DATES[0], [_prow("A", roic=13.90, roe=21.33, de=0.47)]),
                  (_DATES[3], [_prow("A", roic=13.08, roe=20.97, de=0.54)])]
        drift = scr.durability(series)["A"]["drift"]
        self.assertEqual(drift["roic_pct"]["direction"], "down")
        self.assertEqual(drift["debt_eq"]["direction"], "up")
        self.assertEqual(drift["profit_margin_pct"]["direction"], "flat")

    def test_build_history_keys_by_ticker_then_date(self):
        hist = scr.build_history([(_DATES[0], [_prow("X"), _prow("Y")]),
                                  (_DATES[1], [_prow("X")])])
        self.assertEqual(sorted(hist), ["X", "Y"])
        self.assertEqual(sorted(hist["X"]), [_DATES[0], _DATES[1]])


class TestStreakGate(unittest.TestCase):
    def test_short_history_reports_the_gate_unmet_rather_than_relaxing_it(self):
        """Otherwise the first run after a capture outage is a one-day screen wearing a
        durability label."""
        res = scr.rank_durable([(_DATES[0], _universe(600))], n=5, min_streak=3,
                               enforce_freshness=False)
        self.assertFalse(res["streak_gate_met"])
        self.assertEqual(res["durable"], [])
        self.assertEqual(len(res["top"]), 5, "it must still show the one-day ranking")

    def test_with_enough_history_the_gate_filters(self):
        series = [(_DATES[i], _universe(600) + ([_prow("NEW")] if i >= 2 else []))
                  for i in range(4)]
        res = scr.rank_durable(series, n=1000, min_streak=3, enforce_freshness=False)
        durable = {r["ticker"] for r in res["durable"]}
        self.assertIn("T000", durable)
        self.assertNotIn("NEW", durable, "a 2-snapshot name cleared a 3-snapshot gate")
        self.assertIn("NEW", {r["ticker"] for r in res["ranked"]},
                      "it should still be in the unfiltered ranking")

    def test_the_streak_is_a_gate_not_a_rank_dimension(self):
        """A long streak must not reorder names among those that already pass the gate.

        Blending days-passed into magic_rank would let a streak buy forgiveness for an
        expensive multiple, and would change a name's score daily for no reason but the
        passage of time.

        The fixture has to make the two orderings DISAGREE or it proves nothing: MEH has
        twice the streak and a much worse multiple, GOOD is the cheapest and most profitable
        name but appears only in the last two snapshots. Both clear min_streak=2. Ranked on
        the magic formula GOOD wins; ranked with any streak weighting MEH does.
        """
        good = _prow("GOOD", pe=6.0, fwd=6.0, roic=40.0)
        meh = _prow("MEH", pe=15.0, fwd=15.0, roic=11.0)
        series = [(_DATES[0], _filler() + [meh]),
                  (_DATES[1], _filler() + [meh]),
                  (_DATES[2], _filler() + [meh, good]),
                  (_DATES[3], _filler() + [meh, good])]
        res = scr.rank_durable(series, n=1000, min_streak=2, enforce_freshness=False)
        by = {r["ticker"]: r for r in res["durable"]}
        self.assertIn("GOOD", by, "the shorter streak still cleared the gate")
        self.assertIn("MEH", by)
        self.assertEqual(by["GOOD"]["streak"], 2)
        self.assertEqual(by["MEH"]["streak"], 4)
        order = [r["ticker"] for r in res["durable"]]
        self.assertLess(order.index("GOOD"), order.index("MEH"),
                        "the longer streak reordered the ranking")
        self.assertLess(by["GOOD"]["magic_rank"], by["MEH"]["magic_rank"])

    def test_replay_needs_enforce_freshness_off(self):
        """The guard exists to stop a stale LIVE run, not a deliberate replay."""
        with self.assertRaises(ValueError):
            scr.rank_durable([(_DATES[0], _universe(600))], n=5, min_streak=1)


class TestChanges(unittest.TestCase):
    def test_identical_lists_are_unchanged(self):
        c = scr.changes(["A", "B", "C"], ["A", "B", "C"])
        self.assertTrue(c["unchanged"])
        self.assertEqual(c["added"], [])
        self.assertEqual(c["removed"], [])

    def test_added_removed_and_moved(self):
        c = scr.changes(["A", "B", "C"], ["B", "A", "D"])
        self.assertEqual(c["added"], ["D"])
        self.assertEqual(c["removed"], ["C"])
        self.assertEqual(c["held"], ["A", "B"])
        self.assertEqual(c["moved"], {"A": {"from": 1, "to": 2}, "B": {"from": 2, "to": 1}})

    def test_a_reorder_is_not_reported_as_churn(self):
        c = scr.changes(["A", "B"], ["B", "A"])
        self.assertEqual(c["added"], [])
        self.assertEqual(c["removed"], [])
        self.assertFalse(c["unchanged"])


class TestBuyBelowPrice(unittest.TestCase):
    def test_the_lower_of_trailing_and_forward_eps_is_used(self):
        v = scr.buy_below_price({"price": 100.0, "pe": 10.0, "forward_pe": 20.0})
        self.assertEqual(v["eps_used"], 5.0)
        self.assertEqual(v["eps_basis"], "forward")

    def test_trailing_still_wins_when_forward_is_better(self):
        """Conservatism is taking the WORSE of two figures, in both directions."""
        v = scr.buy_below_price({"price": 100.0, "pe": 20.0, "forward_pe": 10.0})
        self.assertEqual(v["eps_used"], 5.0)
        self.assertEqual(v["eps_basis"], "trailing")

    def test_fair_price_and_margin_of_safety(self):
        v = scr.buy_below_price({"price": 100.0, "pe": 10.0, "forward_pe": 10.0})
        self.assertAlmostEqual(v["fair_price"], 10.0 * scr.TARGET_PE)
        self.assertAlmostEqual(v["buy_below"],
                               v["fair_price"] * (1 - scr.MARGIN_OF_SAFETY_PCT / 100.0))

    def test_missing_inputs_return_None_rather_than_a_guess(self):
        self.assertIsNone(scr.buy_below_price({"price": None, "pe": 10.0}))
        self.assertIsNone(scr.buy_below_price({"price": 100.0, "pe": 0}))
        self.assertIsNone(scr.buy_below_price({"price": 100.0, "pe": None}))

    def test_actionable_matches_the_level(self):
        cheap = scr.buy_below_price({"price": 50.0, "pe": 5.0, "forward_pe": 5.0})
        rich = scr.buy_below_price({"price": 200.0, "pe": 40.0, "forward_pe": 40.0})
        self.assertTrue(cheap["actionable"])
        self.assertFalse(rich["actionable"])


class TestThesisBreak(unittest.TestCase):
    """The quality gates decide what to KEEP; the valuation gates decide what to BUY."""

    def test_a_high_pe_is_not_a_thesis_break(self):
        """On a name you own, a rising P/E driven by a rising price is the thesis WORKING.

        This is the exact behaviour the n8n Paper Portfolio gets wrong by exiting whenever a
        holding stops passing the screen.
        """
        self.assertEqual(scr.thesis_break(_prow("W", pe=40.0, fwd=40.0)), [])

    def test_a_low_pe_is_not_a_thesis_break_either(self):
        self.assertEqual(scr.thesis_break(_prow("W", pe=2.0, fwd=2.0)), [])

    def test_quality_collapses_are_breaks(self):
        self.assertEqual(len(scr.thesis_break(_prow("W", roe=3.0))), 1)
        self.assertEqual(len(scr.thesis_break(_prow("W", de=1.8))), 1)
        self.assertEqual(len(scr.thesis_break(_prow("W", margin=1.0))), 1)

    def test_consensus_expecting_earnings_to_fall_is_a_break(self):
        breaks = scr.thesis_break(_prow("W", pe=10.0, fwd=18.0))
        self.assertEqual(len(breaks), 1)
        self.assertIn("earnings to fall", breaks[0])

    def test_a_blank_or_negative_pe_is_a_break(self):
        """2026-11-07: VISN reported a loss and Finviz blanked its P/E."""
        for pe in (None, -4.0):
            breaks = scr.thesis_break(_prow("W", pe=pe, fwd=9.0))
            self.assertEqual(len(breaks), 1)
            self.assertIn("trailing P/E", breaks[0])

    def test_an_intact_name_reports_nothing(self):
        self.assertEqual(scr.thesis_break(_prow("W")), [])


class TestWatchlist(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "watchlist.json")

    def _update(self, make_row, **kw):
        kw.setdefault("min_streak", 3)
        kw.setdefault("add_top", 1)
        kw.setdefault("enforce_freshness", False)
        return scr.update_watchlist(_series(make_row), path=self.path, **kw)

    def test_a_name_is_added_with_a_stored_level(self):
        acts = self._update(lambda d: _prow("AAA", price=100.0))
        self.assertEqual([a["ticker"] for a in acts["added"]], ["AAA"])
        entry = scr.load_watchlist(self.path)["entries"]["AAA"]
        self.assertAlmostEqual(entry["buy_below"], 93.75)
        self.assertEqual(entry["status"], "watching")

    def test_a_name_above_its_level_is_not_actionable(self):
        acts = self._update(lambda d: _prow("AAA", price=100.0))
        self.assertEqual([a for a in acts["actionable"] if a["ticker"] == "AAA"], [])

    def test_the_anchor_is_sticky_so_a_falling_price_cannot_drag_it_down(self):
        """The design decision most likely to look like a bug later.

        Recomputing the level every run lets a falling price pull it down: estimates get cut,
        EPS falls, "fair value" falls, and the level chases the stock all the way down. That
        is capitulation with extra steps, not patience.
        """
        self._update(lambda d: _prow("AAA", price=100.0))
        self._update(lambda d: _prow("AAA", price=50.0))
        entry = scr.load_watchlist(self.path)["entries"]["AAA"]
        self.assertAlmostEqual(entry["buy_below"], 93.75, msg="the stored level moved")
        self.assertAlmostEqual(entry["current_buy_below"], 46.875,
                               msg="today's level must still be visible for comparison")

    def test_a_price_through_the_stored_level_is_actionable(self):
        self._update(lambda d: _prow("AAA", price=100.0))
        acts = self._update(lambda d: _prow("AAA", price=50.0))
        self.assertEqual([a["ticker"] for a in acts["actionable"]], ["AAA"])

    def test_reanchoring_is_explicit_never_silent(self):
        self._update(lambda d: _prow("AAA", price=100.0))
        acts = self._update(lambda d: _prow("AAA", price=50.0), reanchor=True)
        entry = scr.load_watchlist(self.path)["entries"]["AAA"]
        self.assertAlmostEqual(entry["buy_below"], 46.875)
        self.assertEqual(acts["reanchored"], ["AAA"])
        self.assertEqual(entry["anchored_on"], _DATES[-1])

    def test_a_thesis_break_stops_the_buy_logic(self):
        self._update(lambda d: _prow("AAA", price=100.0))
        acts = self._update(lambda d: _prow("AAA", price=10.0, roe=2.0), add_top=0)
        self.assertEqual(acts["thesis_broken"][0]["ticker"], "AAA")
        self.assertEqual(acts["actionable"], [],
                         "a broken name was also reported as a buy")
        entry = scr.load_watchlist(self.path)["entries"]["AAA"]
        self.assertEqual(entry["status"], "thesis_broken")
        self.assertTrue(entry["thesis_break_reasons"])

    def test_absence_is_flagged_not_dropped(self):
        self._update(lambda d: _prow("AAA", price=100.0))
        acts = scr.update_watchlist([(d, _filler() + [_prow("OTHER")]) for d in _DATES],
                                    path=self.path, min_streak=3, add_top=0,
                                    enforce_freshness=False)
        self.assertIn("AAA", acts["missing"])
        entry = scr.load_watchlist(self.path)["entries"]
        self.assertIn("AAA", entry, "a missing name was deleted from the watchlist")
        self.assertEqual(entry["AAA"]["missing_since"], _DATES[-1])

    def test_a_malformed_watchlist_raises_rather_than_being_overwritten(self):
        bad = os.path.join(self.dir, "bad.json")
        with open(bad, "w") as fh:
            json.dump({"nope": 1}, fh)
        with self.assertRaises(ValueError) as e:
            scr.load_watchlist(bad)
        self.assertIn("Refusing to overwrite", str(e.exception))
        with open(bad) as fh:
            self.assertEqual(json.load(fh), {"nope": 1}, "the file was modified")

    def test_a_missing_watchlist_is_an_empty_one_not_an_error(self):
        wl = scr.load_watchlist(os.path.join(self.dir, "nothing-here.json"))
        self.assertEqual(wl["entries"], {})

    def test_dry_run_writes_nothing(self):
        acts = self._update(lambda d: _prow("BBB"), dry_run=True)
        self.assertTrue(acts["added"])
        self.assertFalse(os.path.exists(self.path))

    def test_a_second_run_adds_nothing_new(self):
        first = self._update(lambda d: _prow("AAA", price=100.0))
        second = self._update(lambda d: _prow("AAA", price=100.0))
        self.assertEqual([a["ticker"] for a in first["added"]], ["AAA"])
        self.assertEqual([a["ticker"] for a in second["added"]], [])


class TestWatchlistAgainstTheRealSnapshot(unittest.TestCase):
    """The regression that only real data exposed."""

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(FIXTURE):
            raise unittest.SkipTest("%s is gitignored and not on this machine" % FIXTURE)
        cls.asof, cls.rows = src.load_local(FIXTURE)
        cls.series = [("2026-08-%02d" % (11 + i), cls.rows) for i in range(4)]

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "watchlist.json")

    def test_a_name_that_qualifies_and_is_already_cheap_is_a_buy_not_a_wait(self):
        """The first version price-checked only PRE-EXISTING entries.

        So a name that qualified AND was already below its level was filed as "waiting". On
        this capture that was five of the first eight additions — SLDE at $21.80 against a
        $34.70 level, reported as not yet cheap enough. A cheap business does not wait
        politely to be discovered.
        """
        acts = scr.update_watchlist(self.series, path=self.path, min_streak=3, add_top=8,
                                    enforce_freshness=False)
        actionable = {a["ticker"] for a in acts["actionable"]}
        self.assertIn("SLDE", actionable)
        self.assertEqual(len(acts["added"]), 8)

    def test_the_add_path_and_the_hold_path_agree_exactly(self):
        acts = scr.update_watchlist(self.series, path=self.path, min_streak=3, add_top=8,
                                    enforce_freshness=False)
        actionable = {a["ticker"] for a in acts["actionable"]}
        for a in acts["added"]:
            below = a["discount_needed_pct"] < 0
            self.assertEqual(below, a["ticker"] in actionable,
                             "%s: below=%s actionable=%s"
                             % (a["ticker"], below, a["ticker"] in actionable))

    def test_waiting_never_lists_a_name_already_through_its_level(self):
        acts = scr.update_watchlist(self.series, path=self.path, min_streak=3, add_top=8,
                                    enforce_freshness=False)
        report = scr.watchlist_report(acts, scr.load_watchlist(self.path))
        actionable = {a["ticker"] for a in acts["actionable"]}
        tail = report.split("WAITING")[-1] if "WAITING" in report else ""
        listed = [ln.strip().split()[0] for ln in tail.splitlines() if ln.startswith("  ")]
        self.assertTrue(listed, "the fixture should leave some names waiting")
        for t in listed:
            self.assertNotIn(t, actionable)

    def test_not_every_qualifying_name_is_actionable(self):
        """If everything were a buy the level would be doing no work."""
        acts = scr.update_watchlist(self.series, path=self.path, min_streak=3, add_top=8,
                                    enforce_freshness=False)
        self.assertLess(len({a["ticker"] for a in acts["actionable"]}), 8)

    def test_the_report_renders_without_raising(self):
        acts = scr.update_watchlist(self.series, path=self.path, min_streak=3, add_top=8,
                                    enforce_freshness=False)
        self.assertIn("watchlist", scr.watchlist_report(acts, scr.load_watchlist(self.path)))


class TestDryRunReportsWhatTheRealRunWouldDo(unittest.TestCase):
    """A preview that hides names is worse than no preview.

    The report used to be rendered against a watchlist RE-READ FROM DISK while the actions
    came from memory. A dry run writes nothing, so the two disagreed and entries fell through
    every section of the report without a word.
    """

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(FIXTURE):
            raise unittest.SkipTest("%s is gitignored and not on this machine" % FIXTURE)
        cls.asof, cls.rows = src.load_local(FIXTURE)
        cls.series = [("2026-08-%02d" % (11 + i), cls.rows) for i in range(4)]

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "watchlist.json")

    def _seed(self):
        return scr.update_watchlist(self.series, path=self.path, add_top=8,
                                    enforce_freshness=False)

    def test_the_reconciled_watchlist_comes_back_with_the_actions(self):
        acts = self._seed()
        self.assertEqual(len(acts["watchlist"]["entries"]), acts["entries"])

    def test_a_dry_run_reports_against_memory_not_the_stale_file(self):
        """The bug itself. Seed, move a price so the stored state is out of date, then dry
        run: the report must describe today, not what the file still says."""
        self._seed()
        wl = scr.load_watchlist(self.path)
        victim = sorted(wl["entries"])[0]
        wl["entries"][victim]["last_price"] = 0.01      # stale, absurdly below its level
        scr.save_watchlist(wl, self.path)

        acts = scr.update_watchlist(self.series, path=self.path, add_top=8,
                                    enforce_freshness=False, dry_run=True)
        self.assertTrue(acts["dry_run"])
        # memory recomputed a real price for it; the stale 0.01 must not survive
        self.assertNotEqual(acts["watchlist"]["entries"][victim]["last_price"], 0.01)
        self.assertEqual(scr.load_watchlist(self.path)["entries"][victim]["last_price"], 0.01)

    def test_every_entry_appears_somewhere_in_the_report(self):
        """The silent drop, stated as an invariant rather than a symptom."""
        acts = self._seed()
        report = scr.watchlist_report(acts, acts["watchlist"])
        for ticker in acts["watchlist"]["entries"]:
            self.assertIn(ticker, report, ticker + " vanished from the report")

    def test_an_entry_with_no_price_is_named_not_dropped(self):
        acts = self._seed()
        acts["watchlist"]["entries"]["GHOST"] = {"ticker": "GHOST", "status": "watching"}
        report = scr.watchlist_report(acts, acts["watchlist"])
        self.assertIn("GHOST", report)
        self.assertIn("NO PRICE OR NO LEVEL", report)

    def test_dry_run_and_real_run_report_the_same_names(self):
        """The whole point of a preview."""
        self._seed()
        dry = scr.update_watchlist(self.series, path=self.path, add_top=8,
                                   enforce_freshness=False, dry_run=True)
        real = scr.update_watchlist(self.series, path=self.path, add_top=8,
                                    enforce_freshness=False)
        self.assertEqual(set(dry["watchlist"]["entries"]), set(real["watchlist"]["entries"]))


class TestSectorStrength(unittest.TestCase):
    """The rotation dimension added 2026-09-04."""

    @staticmethod
    def _mixed(strong_n=20, weak_n=20, strong=10.0, weak=-10.0):
        rows = []
        for i in range(strong_n):
            r = _row(ticker="S%03d" % i, sector="Energy")
            r["sma200_pct"] = strong
            rows.append(r)
        for i in range(weak_n):
            r = _row(ticker="W%03d" % i, sector="Utilities")
            r["sma200_pct"] = weak
            rows.append(r)
        return rows

    def test_a_thin_sector_is_omitted_not_reported_weakly(self):
        rows = self._mixed(strong_n=20, weak_n=scr.MIN_SECTOR_NAMES - 1)
        st = scr.sector_strength(rows)
        self.assertIn("Energy", st)
        self.assertNotIn("Utilities", st)

    def test_median_not_mean_so_one_outlier_cannot_carry_a_sector(self):
        rows = self._mixed(strong_n=0, weak_n=21, weak=-5.0)
        rows[0]["sma200_pct"] = 10000.0          # one moonshot
        st = scr.sector_strength(rows)["Utilities"]
        self.assertEqual(st["median_sma200_pct"], -5.0)
        self.assertLess(st["breadth_pct"], 10.0)

    def test_breadth_separates_a_broad_move_from_a_carried_one(self):
        rows = self._mixed(strong_n=0, weak_n=20, weak=-1.0)
        for r in rows[:10]:
            r["sma200_pct"] = 1.0
        self.assertEqual(scr.sector_strength(rows)["Utilities"]["breadth_pct"], 50.0)

    def test_missing_sma200_is_skipped_not_counted_as_zero(self):
        rows = self._mixed(strong_n=30, weak_n=0)
        for r in rows[:10]:
            r["sma200_pct"] = None
        st = scr.sector_strength(rows)["Energy"]
        self.assertEqual(st["n"], 20)          # the 10 blanks are absent, not zeros

    def test_strength_is_measured_on_the_whole_universe_not_the_survivors(self):
        """The circularity guard. Gated candidates are the cheap names by construction, so a
        strength reading taken from them would rank cheap stocks by how cheap stocks did."""
        rows = self._mixed(strong_n=300, weak_n=300)
        for r in rows:                       # every Energy name fails the gates
            if r["sector"] == "Energy":
                r["roe_pct"] = 1.0
        res = scr.screen(rows, "2026-08-14", enforce_freshness=False)
        self.assertTrue(all(c["sector"] == "Utilities" for c in res["candidates"]))
        self.assertIn("Energy", res["sector_strength"])   # still measured

    def test_rank_is_unchanged_when_rotation_is_off(self):
        rows = self._mixed(strong_n=20, weak_n=20)
        base = [r["ticker"] for r in scr.rank(rows)]
        self.assertEqual([r["ticker"] for r in scr.rank(rows, None)], base)

    def test_a_strong_sector_outranks_an_identical_name_in_a_weak_one(self):
        rows = self._mixed(strong_n=20, weak_n=20)
        st = scr.sector_strength(rows)
        ranked = {r["ticker"]: r["magic_rank"] for r in scr.rank(rows, st)}
        self.assertLess(ranked["S000"], ranked["W000"])

    def test_an_unmeasured_sector_sorts_last_rather_than_middling(self):
        rows = self._mixed(strong_n=20, weak_n=20)
        odd = _row(ticker="ODD", sector="Nowhere")
        odd["sma200_pct"] = 50.0             # thin sector: omitted from strength
        rows.append(odd)
        st = scr.sector_strength(rows)
        by = {r["ticker"]: r for r in scr.rank(rows, st)}
        self.assertIsNone(by["ODD"]["sector_median_sma200_pct"])
        self.assertGreater(by["ODD"]["sector_rank"], by["S000"]["sector_rank"])

    def test_ties_still_share_a_rank_with_the_third_dimension_present(self):
        rows = self._mixed(strong_n=20, weak_n=20)
        st = scr.sector_strength(rows)
        fwd = {r["ticker"]: r["magic_rank"] for r in scr.rank(rows, st)}
        rev = {r["ticker"]: r["magic_rank"] for r in scr.rank(list(reversed(rows)), st)}
        self.assertEqual(fwd, rev)

    def test_top_value_honours_the_switch(self):
        rows = self._mixed(strong_n=300, weak_n=300)
        on = scr.top_value(rows, "2026-08-14", n=5, enforce_freshness=False)
        off = scr.top_value(rows, "2026-08-14", n=5, enforce_freshness=False,
                            sector_rotation=False)
        self.assertTrue(all(r["sector"] == "Energy" for r in on["top"]))
        self.assertIsNone(off["top"][0]["sector_median_sma200_pct"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
