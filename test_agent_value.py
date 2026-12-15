#!/usr/bin/env python3
"""Tests for agent_value: what the book should do, decided without a broker.

The cases that matter are the refusals and the omissions. A planner that proposes a
sensible-looking order is easy; one that declines to act on a stale snapshot, declines to
chase a fallen fair value down, and declines to pick a new name for an empty slot is the
thing being tested here.
"""

import unittest

import agent_value as av


def _row(ticker, price, pe, fwd=None, sector="Financial", **over):
    """A snapshot row with gates passing by default, so a test can break exactly one."""
    r = {"ticker": ticker, "price": price, "pe": pe, "forward_pe": fwd or pe,
         "sector": sector, "roe_pct": 25.0, "debt_eq": 0.3, "profit_margin_pct": 15.0,
         "asof": "2026-10-05",
         # Every name its own industry unless a test says otherwise, so the industry cap
         # only bites where a test sets it up.
         "industry": "Industry of " + ticker}
    r.update(over)
    return r


def _pos(**kw):
    return {"data": {"positions": [
        {"symbol": t, "quantity": "%f" % q, "average_buy_price": "%f" % a}
        for t, (q, a) in kw.items()]}}


def _orders(*orders):
    return {"data": {"orders": [
        dict({"state": "confirmed"}, **o) for o in orders]}}


def _sell(sym, qty, price, oid="oid-1", state="confirmed"):
    return {"id": oid, "symbol": sym, "side": "sell", "quantity": "%f" % qty,
            "price": "%f" % price, "state": state}


def _acct(total=3200.0, cash=400.0):
    return {"data": {"total_value": "%f" % total, "cash": "%f" % cash}}


def _state(**over):
    s = {"ABC": {"ticker": "ABC", "strategy": "value", "target_total": 400.0,
                 "status": "partial", "note": "why"}}
    s.update(over)
    return s


def _plan(rows, state, pos, orders, acct, **kw):
    kw.setdefault("run_date", "2026-10-05")
    return av.plan(rows, "2026-10-05", state, av.positions_from(pos),
                   av.open_orders_from(orders), av.account_from(acct), **kw)


class TestEmergingMarketLimits(unittest.TestCase):
    def test_korea_and_taiwan_are_not_emerging(self):
        """2026-11-11, the owner's call: they are not the risk the limits are for."""
        self.assertNotIn("South Korea", av.EM_COUNTRIES)
        self.assertNotIn("Taiwan", av.EM_COUNTRIES)
        self.assertIn("Kazakhstan", av.EM_COUNTRIES)

    def _by(self, *rows):
        return {r["ticker"]: r for r in rows}

    def _em(self, t, sector="Energy", country="Brazil"):
        return _row(t, 50.0, 5.0, sector=sector, country=country)

    def test_developed_names_are_never_blocked(self):
        by = self._by(self._em("A"))
        self.assertIsNone(av.em_blocked_by(self._em("B", country="USA"), ["A"], by))

    def test_one_per_sector(self):
        by = self._by(self._em("A"))
        self.assertEqual(av.em_blocked_by(self._em("B"), ["A"], by), "sector")
        self.assertIsNone(av.em_blocked_by(self._em("B", sector="Utilities"), ["A"], by))

    def test_a_developed_holding_leaves_the_sector_open(self):
        by = self._by(self._em("A", country="USA"))
        self.assertIsNone(av.em_blocked_by(self._em("B"), ["A"], by))

    def test_six_in_all(self):
        """8 on 2026-10-31; 6 on 2026-11-11 when South Korea and Taiwan came off the list."""
        self.assertEqual(av.MAX_EM_TOTAL, 6)
        held = [self._em("H%d" % i, sector="S%d" % i) for i in range(6)]
        by = self._by(*held)
        self.assertEqual(av.em_blocked_by(self._em("B"), [r["ticker"] for r in held], by), "total")
        self.assertIsNone(av.em_blocked_by(self._em("B"), [r["ticker"] for r in held[:5]], by))


class TestEstimateCut(unittest.TestCase):
    def _plan(self, base, month_ago_rows=None):
        rows = [_row("ABC", 90.0, 9.0)]
        if base is not None:
            month_ago_rows = [_row("ABC", 90.0, 9.0, forward_pe=base)]
        return _plan(rows, _state(), _pos(ABC=(1, 90.0)), _orders(), _acct(total=8000.0, cash=4000.0),
                     month_ago_rows=month_ago_rows, month_ago_asof="2026-09-05")

    def _buys(self, p):
        return [i for i in p["items"] if i["action"] == "place_buy" and i["ticker"] == "ABC"]

    def test_flat_estimates_top_up(self):
        p = self._plan(9.0)
        self.assertTrue(self._buys(p))
        self.assertFalse(p["positions"][0]["estimate_cut"])

    def test_cut_blocks_the_top_up_and_flags_it(self):
        p = self._plan(7.2)                    # implied EPS 12.5 then, 10 now: down 20%
        self.assertFalse(self._buys(p))
        self.assertEqual(p["positions"][0]["estimate_change_pct"], -20.0)
        self.assertTrue(p["positions"][0]["estimate_cut"])
        self.assertTrue(any("ESTIMATE CUT" in n and "20.0%" in n for n in p["notes"]))

    def test_cut_alone_does_not_sell(self):
        p = self._plan(7.2)
        self.assertFalse([i for i in p["items"]
                          if i["action"] == "place_sell" and i.get("reason") == "thesis_break"])

    def test_cut_cancels_a_resting_top_up(self):
        rows = [_row("ABC", 90.0, 9.0)]
        tu = {"id": "tu-1", "symbol": "ABC", "side": "buy", "quantity": "1", "price": "90"}
        p = _plan(rows, _state(), _pos(ABC=(1, 90.0)), _orders(tu),
                  _acct(total=8000.0, cash=4000.0),
                  month_ago_rows=[_row("ABC", 90.0, 9.0, forward_pe=7.2)],
                  month_ago_asof="2026-09-05")
        cancels = [i for i in p["items"] if i["action"] == "cancel"]
        self.assertEqual([c["order_id"] for c in cancels], ["tu-1"])
        self.assertIn("ESTIMATE CUT", cancels[0]["rule"])
        self.assertFalse(self._buys(p))

    def test_resting_top_up_without_a_flag_is_left(self):
        rows = [_row("ABC", 90.0, 9.0)]
        tu = {"id": "tu-1", "symbol": "ABC", "side": "buy", "quantity": "1", "price": "90"}
        p = _plan(rows, _state(), _pos(ABC=(1, 90.0)), _orders(tu),
                  _acct(total=8000.0, cash=4000.0),
                  month_ago_rows=[_row("ABC", 90.0, 9.0)], month_ago_asof="2026-09-05")
        self.assertFalse([i for i in p["items"] if i["action"] == "cancel"])

    def test_just_under_the_line_tops_up(self):
        self.assertTrue(self._buys(self._plan(8.2)))   # down 8.9%

    def test_no_month_old_snapshot_says_so(self):
        p = self._plan(None, month_ago_rows=[])
        self.assertTrue(self._buys(p))
        self.assertTrue(any("Estimate-cut check skipped" in n for n in p["notes"]))

    def test_split_is_not_a_cut(self):
        row, base = _row("ABC", 40.0, 10.0, forward_pe=10.0), _row("ABC", 80.0, 10.0, forward_pe=10.0)
        self.assertIsNone(av.estimate_change_pct(row, base))

    def test_month_ago_date(self):
        dates = ["2026-08-20", "2026-09-03", "2026-09-06", "2026-10-02"]
        self.assertEqual(av.month_ago_date(dates, "2026-10-05"), "2026-09-06")
        self.assertIsNone(av.month_ago_date(["2026-10-02"], "2026-10-05"))


class TestJustReported(unittest.TestCase):
    """VISN, 2026-11-05: bought the evening it reported, on last quarter's EPS."""

    def _hist(self, eps_before, asof="2026-10-02"):
        return [(asof, {"ABC": _row("ABC", 90.0, 90.0 / eps_before)})]

    def test_report_today_with_old_eps_waits(self):
        row = _row("ABC", 80.0, 8.0, earnings_date="Oct 05/b")      # eps 10, as before
        why = av.stale_report(row, "2026-10-05", self._hist(10.0))
        self.assertIn("unchanged since 2026-10-02", why)

    def test_new_eps_posted_goes(self):
        row = _row("ABC", 80.0, 10.0, earnings_date="Oct 05/b")     # eps 8 now
        self.assertIsNone(av.stale_report(row, "2026-10-05", self._hist(10.0)))

    def test_baseline_is_the_last_snapshot_before_the_report(self):
        # Report Friday 10-02 after the close; Monday's run compares with Thursday, not Friday.
        row = _row("ABC", 80.0, 8.0, earnings_date="Oct 02/a")
        hist = [("2026-10-02", {"ABC": _row("ABC", 80.0, 10.0)}),   # Friday: eps 8 (other)
                ("2026-10-01", {"ABC": _row("ABC", 90.0, 9.0)})]    # Thursday: eps 10
        self.assertIn("since 2026-10-01", av.stale_report(row, "2026-10-05", hist))

    def test_outside_the_window_or_ahead_does_not_wait(self):
        hist = self._hist(10.0, asof="2026-09-20")
        for ed in ("Sep 30/a", "Oct 08/b"):
            self.assertIsNone(av.stale_report(_row("ABC", 80.0, 8.0, earnings_date=ed),
                                              "2026-10-05", hist))

    def test_no_baseline_does_not_wait(self):
        row = _row("ABC", 80.0, 8.0, earnings_date="Oct 05/b")
        self.assertIsNone(av.stale_report(row, "2026-10-05", []))
        self.assertIsNone(av.stale_report(row, "2026-10-05", [("2026-10-05", {})]))

    def _topup(self, prior_pe):
        rows = [_row("ABC", 90.0, 9.0, earnings_date="Oct 05/b")]
        return _plan(rows, _state(), _pos(ABC=(1, 90.0)), _orders(),
                     _acct(total=8000.0, cash=4000.0),
                     prior_rows=[_row("ABC", 95.0, prior_pe)], prior_asof="2026-10-02")

    def _buys(self, p):
        return [i for i in p["items"] if i["action"] == "place_buy"]

    def test_top_up_waits_on_old_eps(self):
        p = self._topup(9.5)                                         # eps 10 then and now
        self.assertFalse(self._buys(p))
        self.assertTrue(any(n.startswith("ABC: top-up waits") for n in p["notes"]))

    def test_top_up_goes_once_posted(self):
        self.assertTrue(self._buys(self._topup(7.0)))

    def test_a_full_slot_does_not_wait_on_the_report(self):
        rows = [_row("ABC", 90.0, 9.0, earnings_date="Oct 05/b")]
        p = _plan(rows, _state(), _pos(ABC=(4, 90.0)), _orders(),        # 360 vs a ~304 slot
                  _acct(total=8000.0, cash=4000.0),
                  prior_rows=[_row("ABC", 95.0, 9.5)], prior_asof="2026-10-02")
        self.assertFalse(self._buys(p))
        self.assertFalse(any("top-up waits" in n for n in p["notes"]))

    def test_new_position_waits_and_the_next_name_fills(self):
        real, slots = av._ranked_candidates, av.SLOTS
        av.SLOTS = 2
        self.addCleanup(setattr, av, "SLOTS", slots)
        self.addCleanup(setattr, av, "_ranked_candidates", real)
        new1 = _row("NEW1", 50.0, 5.0, sector="Energy", earnings_date="Oct 05/a",
                    rank_position=1)
        new2 = _row("NEW2", 50.0, 6.0, sector="Utilities", rank_position=2)
        av._ranked_candidates = lambda rows, asof: [new1, new2]
        p = _plan([_row("ABC", 90.0, 9.0), new1, new2], _state(), _pos(ABC=(4, 90.0)),
                  _orders(), _acct(total=3200.0, cash=1600.0),
                  prior_rows=[_row("NEW1", 52.0, 5.2)], prior_asof="2026-10-02")
        self.assertEqual([i["ticker"] for i in p["items"] if i.get("new_position")], ["NEW2"])
        self.assertTrue(any(n.startswith("NEW1: would qualify as a new position, but waits")
                            for n in p["notes"]))


class TestWatchFields(unittest.TestCase):
    """The report's badges read these; the notes say the same in prose."""

    def test_fields_on_a_holding(self):
        rows = [_row("ABC", 100.0, 10.0, earnings_date="Oct 07/a", roe_pct=5.0)]
        p = _plan(rows, _state(), _pos(ABC=(4, 100.0)), _orders(_sell("ABC", 4, 125.0)),
                  _acct(), prior_rows=[_row("ABC", 100.0, 10.0)], prior_asof="2026-10-02")
        b = p["positions"][0]
        self.assertEqual(b["days_to_earnings"], 2)
        self.assertEqual(b["exit_price"], 125.0)
        self.assertEqual(b["thesis_watch"], ["roe"])

    def test_lowering_count(self):
        rows = [_row("ABC", 100.0, 12.5)]                   # fair 100, exit 125
        p = _plan(rows, _state(), _pos(ABC=(4, 100.0)), _orders(_sell("ABC", 4, 125.0)),
                  _acct(), prior_rows=[_row("ABC", 100.0, 12.5)], prior_asof="2026-10-02")
        b = p["positions"][0]
        self.assertEqual((b["lower_count"], b["lower_needed"]), (2, av.REPRICE_LOWER_SNAPSHOTS))


class _NoTrims(unittest.TestCase):
    """These fixtures hold far more than their small slot; trims have their own tests."""

    def setUp(self):
        self._over = av.TRIM_OVER_PCT
        av.TRIM_OVER_PCT = 1e9
        self.addCleanup(setattr, av, "TRIM_OVER_PCT", self._over)


class TestExits(_NoTrims):
    def test_missing_exit_is_planned_at_fair_value(self):
        # price 100, pe 10 -> eps 10 -> fair 125
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(), _acct())
        sells = [i for i in p["items"] if i["action"] == "place_sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["limit_price"], 125.0)
        self.assertEqual(sells[0]["shares"], 4)
        self.assertEqual(sells[0]["time_in_force"], "gtc")

    def test_exit_below_fair_value_is_cancelled_and_repriced(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 118.0)), _acct())
        kinds = [i["action"] for i in p["items"]]
        self.assertEqual(kinds, ["cancel", "place_sell"])
        self.assertEqual(p["items"][0]["order_id"], "oid-1")
        self.assertEqual(p["items"][1]["limit_price"], 125.0)

    def test_a_fallen_fair_value_waits_for_three_snapshots(self):
        """One snapshot of a cut is reported, not acted on."""
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 150.0)), _acct())
        self.assertEqual(p["items"], [])
        self.assertTrue(any("Lowered only once it is 3% under on 3 snapshots in a row; 1 so far"
                            in n for n in p["notes"]))

    def test_exit_is_lowered_after_three_snapshots_under_it(self):
        # Fair values 125 today, 127.5 and 130 before: all 3%+ under the 150 exit. The
        # exit moves to the highest of them, 130.
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 150.0)), _acct(),
                  prior_rows=[_row("ABC", 102.0, 10.0)], prior_asof="2026-10-02",
                  older_rows=[[_row("ABC", 104.0, 10.0)]])
        self.assertEqual([i["action"] for i in p["items"]], ["cancel", "place_sell"])
        self.assertEqual(p["items"][0]["order_id"], "oid-1")
        self.assertEqual(p["items"][1]["limit_price"], 130.0)
        self.assertEqual(p["items"][1]["shares"], 4)
        self.assertIn("lower exit 150.00 -> 130.00", p["items"][1]["rule"])

    def test_a_lowered_exit_under_the_price_still_goes_in(self):
        # Price 140 is above every fair value: the lowered exit sells at once, by design.
        p = _plan([_row("ABC", 140.0, 14.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 150.0)), _acct(),
                  prior_rows=[_row("ABC", 140.0, 14.0)], prior_asof="2026-10-02",
                  older_rows=[[_row("ABC", 140.0, 14.0)]])
        sells = [i for i in p["items"] if i["action"] == "place_sell"]
        self.assertEqual(sells[0]["limit_price"], 125.0)
        self.assertFalse(p["refusals"])

    def test_one_snapshot_near_the_exit_breaks_the_run(self):
        # Two days ago fair value was 147.5: under 150, but not by 3%.
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 150.0)), _acct(),
                  prior_rows=[_row("ABC", 102.0, 10.0)], prior_asof="2026-10-02",
                  older_rows=[[_row("ABC", 118.0, 10.0)]])
        self.assertEqual(p["items"], [])
        self.assertTrue(any("2 so far" in n for n in p["notes"]))

    def test_exit_within_tolerance_is_left_alone(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 124.5)), _acct())
        self.assertEqual(p["items"], [])

    def test_a_short_exit_is_resized_to_the_whole_position(self):
        """HRTG, 2026-10-07: a 1-share top-up filled; the exit still covered 11 of 12."""
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 2, 118.0)), _acct())
        acts = [(i["action"], i.get("shares"), i.get("limit_price")) for i in p["items"]]
        self.assertEqual(acts, [("cancel", None, None), ("place_sell", 4.0, 125.0)])

    def test_a_resized_exit_keeps_a_price_above_fair_value(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 2, 140.0)), _acct())
        self.assertEqual(p["items"][1]["limit_price"], 140.0)    # one snapshot: not lowered
        self.assertTrue(any("1 so far" in n for n in p["notes"]))  # BVN, 2026-11-10

    def test_a_resize_lowers_once_three_snapshots_say_so(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 2, 150.0)), _acct(),
                  prior_rows=[_row("ABC", 102.0, 10.0)], prior_asof="2026-10-02",
                  older_rows=[[_row("ABC", 104.0, 10.0)]])
        acts = [(i["action"], i.get("shares"), i.get("limit_price")) for i in p["items"]]
        self.assertEqual(acts, [("cancel", None, None), ("place_sell", 4.0, 130.0)])
        self.assertIn("lowered from 150.00", p["items"][1]["rule"])

    def test_a_cash_deal_sets_the_exit_under_the_offer(self):
        """DDI, 2026-11-10: a $16.25 tender pins the price; the 30.62 exit can never fill."""
        rows = [_row("ABC", 15.7, 5.0)]
        p = _plan(rows, _state(), _pos(ABC=(36, 13.51)), _orders(_sell("ABC", 36, 30.62)),
                  _acct(), deals={"ABC": {"offer": 16.25, "note": "tender"}})
        acts = [(i["action"], i.get("shares"), i.get("limit_price"), i.get("time_in_force"),
                 i.get("reason")) for i in p["items"]]
        self.assertEqual(acts, [("cancel", None, None, None, None),
                                ("place_sell", 36.0, 16.01, "gtc", "deal")])
        self.assertTrue(any("under a cash deal at 16.25" in n for n in p["notes"]))

    def test_a_standing_deal_exit_is_left_alone(self):
        p = _plan([_row("ABC", 15.7, 5.0)], _state(), _pos(ABC=(36, 13.51)),
                  _orders(_sell("ABC", 36, 16.01)), _acct(), deals={"ABC": {"offer": 16.25}})
        self.assertEqual(p["items"], [])

    def test_a_name_under_a_deal_is_not_bought_and_a_resting_buy_is_cancelled(self):
        """DDI, 2026-12-14: sold at the deal exit 16.01, bought back at 16.17 three days on."""
        real, slots = av._ranked_candidates, av.SLOTS
        av.SLOTS = 2
        self.addCleanup(setattr, av, "SLOTS", slots)
        self.addCleanup(setattr, av, "_ranked_candidates", real)
        ddi = _row("DDI", 16.17, 4.0, sector="Energy", rank_position=1)
        nxt = _row("NXT", 50.0, 6.0, sector="Utilities", rank_position=2)
        av._ranked_candidates = lambda rows, asof: [ddi, nxt]
        deals = {"DDI": {"offer": 16.25}}
        p = _plan([_row("ABC", 90.0, 9.0), ddi, nxt], _state(), _pos(ABC=(4, 90.0)),
                  _orders(), _acct(total=3200.0, cash=1600.0), deals=deals)
        self.assertEqual([i["ticker"] for i in p["items"] if i["action"] == "place_buy"],
                         ["NXT"])
        resting = dict(_sell("DDI", 37, 16.17, oid="b1"), side="buy")
        p = _plan([_row("ABC", 90.0, 9.0), ddi, nxt], _state(), _pos(ABC=(4, 90.0)),
                  _orders(resting), _acct(total=3200.0, cash=1600.0), deals=deals)
        self.assertIn(("cancel", "DDI", "b1"),
                      [(i["action"], i["ticker"], i.get("order_id")) for i in p["items"]])
        self.assertEqual([i["ticker"] for i in p["items"] if i["action"] == "place_buy"],
                         ["NXT"])

    def test_two_open_sells_refuses_rather_than_guessing(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 118.0, "a"), _sell("ABC", 4, 119.0, "b")), _acct())
        self.assertTrue(p["refusals"])

    def test_filled_and_cancelled_orders_are_not_open(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 118.0, state="cancelled")), _acct())
        self.assertEqual([i["action"] for i in p["items"]], ["place_sell"])


class _TwentySlots(unittest.TestCase):
    """Sizing arithmetic in these fixtures is worked at 20 slots."""

    def setUp(self):
        real = av.SLOTS
        av.SLOTS = 20
        self.addCleanup(lambda: setattr(av, "SLOTS", real))


class TestTopUps(_TwentySlots):
    def test_actionable_name_short_of_target_is_topped_up(self):
        # price 100 -> buy_below 93.75, so 90 is actionable. Slot 8000 * .95 / 20 = 380;
        # 2 sh are worth 180, so 200 of room; cash 800 less the 400 kept.
        p = _plan([_row("ABC", 90.0, 9.0)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(_sell("ABC", 2, 112.5)), _acct(total=8000.0, cash=800.0))
        buys = [i for i in p["items"] if i["action"] == "place_buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["shares"], 2)          # 200 room / 90 = 2 whole shares
        self.assertEqual(buys[0]["limit_price"], 90.0)  # option B: the snapshot close
        self.assertEqual(buys[0]["time_in_force"], "gtc")

    def test_price_above_buy_below_parks_the_room(self):
        p = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(_sell("ABC", 2, 125.0)), _acct(total=8000.0))
        self.assertEqual([i["action"] for i in p["items"]], [])
        self.assertTrue(any("Room stays parked" in n for n in p["notes"]))

    def test_room_is_measured_at_todays_price(self):
        # Slot is 3200 * .95 / 20 = 152. One share cost 100 but is worth 50: room 102, not 52,
        # so two shares at 50, whatever target it was bought with.
        st = _state(ABC=dict(_state()["ABC"], target_total=100.0))
        p = _plan([_row("ABC", 50.0, 5.0)], st, _pos(ABC=(1, 100.0)),
                  _orders(_sell("ABC", 1, 125.0)), _acct())
        buys = [i for i in p["items"] if i["action"] == "place_buy"]
        self.assertEqual([(b["ticker"], b["shares"]) for b in buys], [("ABC", 2)])
        self.assertEqual(p["positions"][0]["target_total"], 152.0)

    def test_every_target_is_the_current_slot(self):
        self.assertEqual(av.effective_target(400.0, 160.0), 160.0)
        self.assertEqual(av.effective_target(100.0, 160.0), 160.0)
        self.assertIsNone(av.effective_target(None, 160.0))

    def test_cash_caps_the_top_up(self):
        p = _plan([_row("ABC", 90.0, 9.0)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(_sell("ABC", 2, 112.5)), _acct(total=8000.0, cash=495.0))
        buys = [i for i in p["items"] if i["action"] == "place_buy"]
        self.assertEqual(buys[0]["shares"], 1)              # 95 above the 400 kept in cash

    def test_cash_goes_to_the_holding_furthest_below_its_slot(self):
        # Slot 380, 100 of cash above the 400 kept: AAA is 200 short, ZZZ 290 short.
        rows = [_row("AAA", 90.0, 9.0), _row("ZZZ", 90.0, 9.0)]
        st = {t: {"ticker": t, "target_total": 400.0} for t in ("AAA", "ZZZ")}
        p = _plan(rows, st, _pos(AAA=(2, 100.0), ZZZ=(1, 100.0)),
                  _orders(_sell("AAA", 2, 112.5, "a"), _sell("ZZZ", 1, 112.5, "z")),
                  _acct(total=8000.0, cash=500.0))
        self.assertEqual([i["ticker"] for i in p["items"] if i["action"] == "place_buy"],
                         ["ZZZ"])

    def test_no_buy_spends_into_the_cash_target(self):
        p = _plan([_row("ABC", 90.0, 9.0)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(_sell("ABC", 2, 112.5)), _acct(total=8000.0, cash=400.0))
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])

    def test_a_top_up_under_a_tenth_of_a_slot_is_skipped(self):
        # Slot is 152; 10 of cash above the 160 kept buys one 9.00 share, under its 10%.
        p = _plan([_row("ABC", 9.0, 0.9)], _state(), _pos(ABC=(2, 10.0)),
                  _orders(_sell("ABC", 2, 12.5)), _acct(cash=170.0))
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])
        self.assertTrue(any("under 10% of a slot; skipped" in n for n in p["notes"]))

    def test_room_too_small_for_a_share_buys_nothing(self):
        p = _plan([_row("ABC", 90.0, 9.0)],
                  _state(ABC=dict(_state()["ABC"], target_total=210.0)),
                  _pos(ABC=(2, 100.0)), _orders(_sell("ABC", 2, 112.5)), _acct())
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])

    def test_open_buy_order_blocks_a_second_one(self):
        p = _plan([_row("ABC", 90.0, 9.0)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(_sell("ABC", 2, 112.5),
                          {"id": "b1", "symbol": "ABC", "side": "buy", "quantity": "1.0",
                           "price": "90.0", "state": "confirmed"}), _acct())
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])
        self.assertTrue(any("reserves slot capital" in n for n in p["notes"]))

    def test_no_target_means_no_sizing(self):
        p = _plan([_row("ABC", 90.0, 9.0)],
                  {"ABC": {"ticker": "ABC", "strategy": "value", "target_total": None}},
                  _pos(ABC=(2, 100.0)), _orders(_sell("ABC", 2, 112.5)), _acct())
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])
        self.assertTrue(any("no target_total" in n for n in p["notes"]))


class TestThingsItRefusesToDecide(unittest.TestCase):
    def test_thesis_break_is_reported_not_sold(self):
        p = _plan([_row("ABC", 100.0, 10.0, roe_pct=4.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(_sell("ABC", 4, 125.0)), _acct())
        self.assertFalse([i for i in p["items"] if i["action"] == "place_sell"])
        self.assertTrue(any("THESIS BREAK" in n for n in p["notes"]))

    def test_broken_thesis_is_never_topped_up(self):
        p = _plan([_row("ABC", 90.0, 9.0, debt_eq=2.5)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(_sell("ABC", 2, 112.5)), _acct())
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])

    def test_held_name_absent_from_snapshot_is_left_alone(self):
        p = _plan([_row("OTHER", 10.0, 5.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(), _acct())
        self.assertEqual(p["items"], [])
        self.assertTrue(any("not in the" in n for n in p["notes"]))


class TestTrims(_TwentySlots):
    """Slot is 8000 * .95 / 20 = 380, so a holding is trimmed from 456."""

    def _p(self, shares, price, exit_shares=None, exit_price=125.0, extra=(), **kw):
        orders = [_sell("ABC", exit_shares if exit_shares is not None else shares, exit_price)]
        return _plan([_row("ABC", price, price / 10.0)], _state(), _pos(ABC=(shares, 50.0)),
                     _orders(*(orders + list(extra))), _acct(total=8000.0, cash=800.0), **kw)

    def test_over_the_band_trims_to_the_slot_and_resizes_the_exit(self):
        p = self._p(5, 100.0)                               # worth 500, 120 over
        self.assertEqual([(i["action"], i.get("shares"), i.get("limit_price"),
                           i.get("time_in_force")) for i in p["items"]],
                         [("cancel", None, None, None), ("place_sell", 1, 99.0, "gfd"),
                          ("place_sell", 4.0, 125.0, "gtc")])
        self.assertEqual(p["items"][1]["reason"], "trim")

    def test_under_the_band_is_left_alone(self):
        self.assertEqual(self._p(4, 110.0, exit_price=137.5)["items"], [])     # worth 440

    def test_a_raised_exit_carries_its_new_price(self):
        p = self._p(5, 100.0, exit_price=100.5)             # fair 125 is above the exit
        self.assertEqual([i.get("limit_price") for i in p["items"]], [None, 99.0, 125.0])

    def test_no_trim_when_the_exit_is_at_or_under_the_price(self):
        # The exit sells the whole position anyway.
        p = self._p(5, 130.0, exit_price=130.0, prior_rows=[], prior_asof=None)
        self.assertFalse([i for i in p["items"] if i.get("reason") == "trim"])

    def test_a_trim_that_did_not_fill_is_tried_again_at_todays_size(self):
        p = self._p(5, 100.0, exit_shares=4)                # exit left at 4 of 5
        self.assertEqual([(i["action"], i.get("shares")) for i in p["items"]],
                         [("cancel", None), ("place_sell", 1), ("place_sell", 4.0)])

    def test_a_rerun_leaves_an_open_trim_alone(self):
        day = dict(_sell("ABC", 1, 99.0, "t"), time_in_force="gfd")
        p = self._p(5, 100.0, exit_shares=4, extra=[day])
        self.assertEqual(p["items"], [])
        self.assertFalse(p["refusals"])
        self.assertTrue(any("day sell" in n for n in p["notes"]))

    def test_a_single_share_over_its_slot_is_not_sold(self):
        self.assertEqual(av.trim_shares(1, 600.0, 380.0), 0)

    def test_a_thesis_break_seen_today_is_not_trimmed(self):
        p = _plan([_row("ABC", 100.0, 10.0, roe_pct=4.0)], _state(), _pos(ABC=(5, 50.0)),
                  _orders(_sell("ABC", 5, 125.0)), _acct(total=8000.0, cash=800.0))
        self.assertFalse([i for i in p["items"] if i.get("reason") == "trim"])


class TestThesisBreakExit(unittest.TestCase):
    """Sold only when the SAME gate fails on two consecutive snapshots."""

    def _p(self, today, prior, sells=()):
        return av.plan([today], "2026-10-05", _state(), av.positions_from(_pos(ABC=(4, 100.0))),
                       av.open_orders_from(_orders(*sells)), av.account_from(_acct()),
                       run_date="2026-10-05", prior_rows=prior, prior_asof="2026-10-02")

    def test_one_bad_day_is_reported_not_sold(self):
        p = self._p(_row("ABC", 100.0, 10.0, roe_pct=4.0), [_row("ABC", 100.0, 10.0)])
        self.assertFalse([i for i in p["items"] if i.get("reason") == "thesis_break"])
        self.assertTrue(any("Not sold yet" in n for n in p["notes"]))

    def test_no_prior_snapshot_waits(self):
        p = self._p(_row("ABC", 100.0, 10.0, roe_pct=4.0), None)
        self.assertFalse([i for i in p["items"] if i.get("reason") == "thesis_break"])
        self.assertTrue(any("no earlier snapshot" in n for n in p["notes"]))

    def test_two_bad_days_on_the_same_gate_sell(self):
        p = self._p(_row("ABC", 100.0, 10.0, roe_pct=4.0),
                    [_row("ABC", 101.0, 10.0, roe_pct=5.0)],
                    sells=[_sell("ABC", 4, 125.0, "fv-1")])
        kinds = [(i["action"], i.get("reason")) for i in p["items"]]
        self.assertEqual(kinds, [("cancel", None), ("place_sell", "thesis_break")])
        sale = p["items"][1]
        self.assertEqual(sale["shares"], 4)
        self.assertEqual(sale["limit_price"], 97.0)          # 3% under the 100.00 close
        self.assertEqual(sale["time_in_force"], "gfd")
        self.assertEqual(p["items"][0]["order_id"], "fv-1")

    def test_different_gates_on_two_days_do_not_confirm(self):
        """ROE glitching one day and debt the next is noise, not a pattern."""
        p = self._p(_row("ABC", 100.0, 10.0, roe_pct=4.0),
                    [_row("ABC", 100.0, 10.0, debt_eq=2.0)])
        self.assertFalse([i for i in p["items"] if i.get("reason") == "thesis_break"])

    def test_a_confirmed_break_gets_no_top_up_or_reprice(self):
        p = self._p(_row("ABC", 90.0, 9.0, roe_pct=4.0), [_row("ABC", 90.0, 9.0, roe_pct=4.0)],
                    sells=[_sell("ABC", 4, 100.0)])
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])
        self.assertEqual([i for i in p["items"] if i["action"] == "place_sell"][0]["reason"],
                         "thesis_break")

    def test_a_break_seen_today_cancels_a_resting_top_up(self):
        tu = {"id": "tu-1", "symbol": "ABC", "side": "buy", "quantity": "1", "price": "90"}
        p = self._p(_row("ABC", 90.0, 9.0, roe_pct=4.0), [_row("ABC", 90.0, 9.0)], sells=[tu])
        self.assertEqual([i["order_id"] for i in p["items"] if i["action"] == "cancel"],
                         ["tu-1"])
        self.assertFalse([i for i in p["items"] if i["action"] == "place_buy"])

    def test_a_confirmed_break_cancels_a_resting_top_up(self):
        tu = {"id": "tu-1", "symbol": "ABC", "side": "buy", "quantity": "1", "price": "90"}
        p = self._p(_row("ABC", 100.0, 10.0, roe_pct=4.0), [_row("ABC", 100.0, 10.0, roe_pct=4.0)],
                    sells=[tu])
        self.assertEqual([(i["action"], i.get("order_id")) for i in p["items"]],
                         [("cancel", "tu-1"), ("place_sell", None)])

    def test_a_confirmed_break_with_no_open_exit_just_sells(self):
        p = self._p(_row("ABC", 100.0, 10.0, roe_pct=4.0), [_row("ABC", 100.0, 10.0, roe_pct=4.0)])
        self.assertEqual([i["action"] for i in p["items"]], ["place_sell"])


class TestNoUsablePE(unittest.TestCase):
    """2026-11-07: VISN lost its P/E after a loss and was skipped, thesis checks included."""

    def _p(self, today, prior, sells=()):
        return av.plan([today], "2026-10-05", _state(), av.positions_from(_pos(ABC=(4, 10.0))),
                       av.open_orders_from(_orders(*sells)), av.account_from(_acct()),
                       run_date="2026-10-05", prior_rows=prior, prior_asof="2026-10-02")

    def test_blank_pe_is_the_earnings_gate(self):
        self.assertEqual(av.broken_gates(_row("ABC", 10.0, None, fwd=9.0)), {"earnings"})
        self.assertEqual(av.broken_gates(_row("ABC", 10.0, -3.0, fwd=9.0)), {"earnings"})
        self.assertEqual(av.broken_gates(_row("ABC", 10.0, 6.0)), set())

    def test_first_day_is_booked_and_reported_not_sold(self):
        p = self._p(_row("ABC", 5.5, None, fwd=9.0, profit_margin_pct=-6.3),
                    [_row("ABC", 5.4, 5.9, fwd=7.7)], sells=[_sell("ABC", 4, 8.0)])
        self.assertEqual(p["items"], [])                     # exit left alone, no top-up
        [b] = p["positions"]
        self.assertEqual((b["ticker"], b["price"], b["fair"], b["valued"]),
                         ("ABC", 5.5, None, False))
        self.assertTrue(any("THESIS BREAK seen today" in n and "trailing P/E" in n
                            for n in p["notes"]))
        self.assertTrue(any("no usable P/E" in n and "Thesis checks ran" in n
                            for n in p["notes"]))

    def test_second_day_sells(self):
        p = self._p(_row("ABC", 5.5, None, fwd=9.0, profit_margin_pct=-6.3),
                    [_row("ABC", 5.6, None, fwd=9.0, profit_margin_pct=-6.3)],
                    sells=[_sell("ABC", 4, 8.0, "fv-1")])
        kinds = [(i["action"], i.get("reason")) for i in p["items"]]
        self.assertEqual(kinds, [("cancel", None), ("place_sell", "thesis_break")])
        self.assertIn("earnings/margin", p["items"][1]["rule"])
        self.assertEqual(p["items"][1]["limit_price"], 5.33)  # 3% under the 5.50 close


class TestBookSize(unittest.TestCase):
    def test_twenty_five_slots(self):
        """8 -> 10 on 2026-10-06, 10 -> 20 on 2026-10-07, 20 -> 25 on 2026-10-31."""
        self.assertEqual(av.SLOTS, 25)


class TestReplacement(unittest.TestCase):
    """An empty slot is filled for diversification, or left as cash."""

    def setUp(self):
        # These cases are written around an eight-slot book (seven held = one empty); they
        # test the slot logic, not the live slot count.
        real = av.SLOTS
        av.SLOTS = 8
        self.addCleanup(lambda: setattr(av, "SLOTS", real))
        self._real = av._ranked_candidates
        self.ranked = []
        av._ranked_candidates = lambda rows, asof: self.ranked
        self.addCleanup(lambda: setattr(av, "_ranked_candidates", self._real))

    def _cand(self, t, sector, rank, price=50.0, pe=6.0, **over):
        r = _row(t, price, pe, sector=sector, **over)
        r["rank_position"] = rank
        return r

    def _book(self, sectors):
        """Held names with given sectors; seven held means one empty slot."""
        rows, pos, st = [], {}, {}
        for i, sec in enumerate(sectors):
            t = "H%d" % i
            rows.append(_row(t, 100.0, 10.0, sector=sec))
            pos[t] = (4, 100.0)
            st[t] = {"ticker": t, "target_total": 400.0}
        return rows, pos, st

    def _plan(self, rows, pos, st, acct=None, orders=None, sales=None):
        return av.plan(rows + self.ranked, "2026-10-05", st, av.positions_from(_pos(**pos)),
                       av.open_orders_from(orders or _orders()),
                       av.account_from(acct or _acct(total=3200.0, cash=400.0)),
                       run_date="2026-10-05", recent_sales=sales or {})

    def _new(self, p):
        return [i for i in p["items"] if i.get("new_position")]

    def test_an_unheld_sector_beats_a_better_ranked_held_one(self):
        rows, pos, st = self._book(["Financial"] * 1 + ["Energy"] * 1 + ["Tech"] * 5)
        self.ranked = [self._cand("FIN2", "Financial", 1), self._cand("UTL", "Utilities", 9)]
        new = self._new(self._plan(rows, pos, st))
        self.assertEqual([i["ticker"] for i in new], ["UTL"])
        self.assertIn("new to the book", new[0]["rule"])

    def test_a_new_sector_outside_the_top_30_loses_to_rank(self):
        """The EVER-over-YALA case: rank 68 in a new sector vs rank 10 in a held one."""
        rows, pos, st = self._book(["Tech"] + ["Financial"] * 2 + ["Energy"] * 2 +
                                   ["Health"] * 2)
        self.ranked = [self._cand("YALA", "Tech", 10), self._cand("EVER", "Comms", 68)]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))],
                         ["YALA"])

    def test_a_new_sector_at_the_limit_still_wins(self):
        rows, pos, st = self._book(["Tech"] + ["Financial"] * 2 + ["Energy"] * 2 +
                                   ["Health"] * 2)
        self.ranked = [self._cand("YALA", "Tech", 10), self._cand("NEW", "Comms", 30)]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))],
                         ["NEW"])

    def test_no_sector_gets_a_fifth_name(self):
        rows, pos, st = self._book(["Financial"] * 4 + ["Tech"] * 3)
        self.ranked = [self._cand("FIN5", "Financial", 1)]
        p = self._plan(rows, pos, st)
        self.assertFalse(self._new(p))
        self.assertTrue(any("SLOT EMPTY" in n for n in p["notes"]))

    def test_a_second_emerging_market_name_in_a_sector_is_passed_over(self):
        rows, pos, st = self._book(["Energy"] + ["Tech"] * 6)
        rows[0]["country"] = "Brazil"
        self.ranked = [self._cand("EM2", "Energy", 1, country="Argentina"),
                       self._cand("USA2", "Energy", 2, country="USA")]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))], ["USA2"])

    def test_a_held_industry_blocks_a_name_even_with_sector_room(self):
        """A second name in a held industry fits the sector cap but not the industry cap."""
        rows, pos, st = self._book(["Tech"] + ["Health"] * 6)
        rows[0]["industry"] = "Software - Infrastructure"
        self.ranked = [self._cand("OSPN", "Tech", 1, industry="Software - Infrastructure"),
                       self._cand("YALA", "Tech", 5, industry="Software - Application")]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))],
                         ["YALA"])

    def test_reinsurers_count_as_the_same_industry_as_pc_insurers(self):
        rows, pos, st = self._book(["Financial"] + ["Tech"] * 6)
        rows[0]["industry"] = "Insurance - Property & Casualty"
        self.ranked = [self._cand("RNR", "Financial", 1, industry="Insurance - Reinsurance"),
                       self._cand("APAM", "Financial", 3, industry="Asset Management")]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))], ["APAM"])

    def test_oil_and_gas_industries_count_separately(self):
        """Ungrouped 2026-10-13: holding an E&P name, a refiner is a different industry."""
        rows, pos, st = self._book(["Energy"] + ["Tech"] * 6)
        rows[0]["industry"] = "Oil & Gas E&P"
        self.ranked = [self._cand("PARR", "Energy", 1,
                                  industry="Oil & Gas Refining & Marketing"),
                       self._cand("UEC", "Energy", 40, industry="Uranium")]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))], ["PARR"])

    def test_two_empty_slots_do_not_fill_with_one_industry(self):
        rows, pos, st = self._book(["Tech"] * 6)
        self.ranked = [self._cand("FRO", "Energy", 1, price=20.0, industry="Oil & Gas Midstream"),
                       self._cand("TNK", "Energy", 2, price=20.0, industry="Oil & Gas Midstream"),
                       self._cand("UTL", "Utilities", 40, price=20.0)]
        p = self._plan(rows, pos, st, acct=_acct(total=3200.0, cash=900.0))
        self.assertEqual([i["ticker"] for i in self._new(p)], ["FRO", "UTL"])

    def test_a_pending_buy_holds_its_industry(self):
        rows, pos, st = self._book(["Tech"] * 6)
        rows.append(_row("PEND", 50.0, 6.0, sector="Energy", industry="Oil & Gas Midstream"))
        # UTL ranks outside the top 30, so only the industry cap keeps DHT out.
        self.ranked = [self._cand("DHT", "Energy", 1, industry="Oil & Gas Midstream"),
                       self._cand("UTL", "Utilities", 40)]
        p = self._plan(rows, pos, st, orders=_orders(
            {"symbol": "PEND", "side": "buy", "quantity": "8", "price": "50", "id": "b1",
             "type": "limit", "time_in_force": "gtc"}))
        self.assertEqual([i["ticker"] for i in self._new(p)], ["UTL"])

    def test_the_industry_group_falls_back_to_the_finviz_label(self):
        self.assertEqual(av.industry_group({"industry": "Insurance - Diversified"}),
                         "Insurance underwriting")
        self.assertEqual(av.industry_group({"industry": "Solar"}), "Solar")
        self.assertIsNone(av.industry_group({}))
        self.assertIsNone(av.industry_group(None))

    def test_a_held_sector_under_the_cap_is_used_when_nothing_new_qualifies(self):
        rows, pos, st = self._book(["Financial"] + ["Energy"] * 2 + ["Tech"] * 2 +
                                   ["Health"] * 2)
        self.ranked = [self._cand("FIN2", "Financial", 4)]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))], ["FIN2"])

    def test_a_third_name_in_a_sector_is_allowed(self):
        """The 2026-10-06 change: two Tech names held, the third is no longer blocked."""
        rows, pos, st = self._book(["Tech"] * 2 + ["Energy"] * 2 + ["Financial"] * 2 +
                                   ["Health"])
        self.ranked = [self._cand("TECH3", "Tech", 2)]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))],
                         ["TECH3"])

    def test_a_cancelled_pending_buy_can_be_picked_again(self):
        """EVER: cancelled by the user 2026-10-06; on 10-07 they asked for it to be buyable."""
        rows, pos, st = self._book(["Tech"] * 7)
        st["EVER"] = {"ticker": "EVER", "status": "pending", "target_total": 400.0}
        self.ranked = [self._cand("EVER", "Comms", 1), self._cand("UTL", "Utilities", 5)]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))], ["EVER"])

    def test_a_pending_buy_still_working_is_left_alone(self):
        rows, pos, st = self._book(["Tech"] * 6)
        st["EVER"] = {"ticker": "EVER", "status": "pending", "target_total": 400.0}
        rows.append(_row("EVER", 19.0, 6.0, sector="Comms"))
        self.ranked = [self._cand("UTL", "Utilities", 5)]
        p = self._plan(rows, pos, st, orders=_orders(
            {"symbol": "EVER", "side": "buy", "quantity": "21", "price": "19.39", "id": "b1",
             "type": "limit", "time_in_force": "gtc"}))
        self.assertEqual([i["ticker"] for i in self._new(p)], ["UTL"])

    def test_more_empty_slots_than_order_room_fill_what_fits(self):
        """2026-10-07: more empty slots than the buy ceiling (10 since 2026-11-12). Fill
        what fits, not refuse.

        The one holding here has no standing exit; its sell does not use buy room, so all
        ten buys go to new positions.
        """
        av.SLOTS = 14
        rows, pos, st = self._book(["Tech"])
        self.ranked = [self._cand("N%d" % i, "S%d" % i, i + 1, price=10.0) for i in range(14)]
        p = self._plan(rows, pos, st, acct=_acct(total=20000.0, cash=15000.0))
        self.assertEqual(p["refusals"], [])
        self.assertEqual(len(p["items"]), 11)                    # the exit plus 10 buys
        self.assertEqual(len(self._new(p)), 10)
        self.assertTrue(any("13 slots empty; 10 filled this run" in n for n in p["notes"]))

    def test_new_positions_come_before_top_ups(self):
        """2026-10-07: $12 and $33 top-ups took buy room that new slots needed."""
        av.SLOTS = 14
        rows, pos, st = self._book(["Tech"])
        rows[0].update(price=50.0, pe=5.0, forward_pe=5.0)   # well below its buy-below
        st["H0"]["target_total"] = 1000.0           # with room to top up
        self.ranked = [self._cand("N%d" % i, "S%d" % i, i + 1, price=10.0) for i in range(14)]
        p = self._plan(rows, pos, st, acct=_acct(total=20000.0, cash=15000.0),
                       orders=_orders(_sell("H0", 4, 200.0)))
        buys = [i for i in p["items"] if i["action"] == "place_buy"]
        self.assertEqual(len(buys), 10)
        self.assertTrue(all(i.get("new_position") for i in buys))
        self.assertTrue(any("H0: top-up of" in n and "deferred" in n
                            and "10 buys went 10 to new positions." in n for n in p["notes"]))

    def test_deferral_note_names_what_the_buys_went_to(self):
        """2026-11-05: the note said 'new positions first' when all 8 buys were top-ups."""
        top = {"action": "place_buy", "ticker": "T"}
        new = {"action": "place_buy", "ticker": "N", "new_position": True}
        sell = {"action": "place_sell", "ticker": "S"}
        self.assertEqual(av._buy_cap_used([top] * 8 + [sell], 8),
                         "this run's 8 buys went 8 to top-ups further below their slot.")
        self.assertEqual(av._buy_cap_used([new] * 7 + [top], 8),
                         "this run's 8 buys went 7 to new positions and 1 to top-up further "
                         "below its slot.")

    def test_a_name_below_rank_100_is_not_bought(self):
        """2026-10-07: ranks 81-194 were filling slots. Past 100 the slot stays cash."""
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("DEEP", "Utilities", 101)]
        p = self._plan(rows, pos, st)
        self.assertFalse(self._new(p))
        self.assertTrue(any("SLOT EMPTY: no name in the screen's top 100" in n
                            for n in p["notes"]))
        self.assertFalse(any("filled this run" in n for n in p["notes"]))
        self.ranked = [self._cand("EDGE", "Utilities", 100)]
        self.assertEqual([i["ticker"] for i in self._new(self._plan(rows, pos, st))], ["EDGE"])

    def test_a_recently_sold_name_is_not_bought_back(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("NUTX", "Healthcare", 1), self._cand("UTL", "Utilities", 5)]
        p = self._plan(rows, pos, st, sales={"NUTX": "2026-09-14"})
        self.assertEqual([i["ticker"] for i in self._new(p)], ["UTL"])

    def test_a_name_above_buy_below_is_not_bought(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("PRICY", "Utilities", 1, price=100.0, pe=12.0)]
        self.assertFalse(self._new(self._plan(rows, pos, st)))

    def test_nothing_qualifies_leaves_cash(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = []
        p = self._plan(rows, pos, st)
        self.assertFalse(self._new(p))
        self.assertTrue(any("stays cash" in n for n in p["notes"]))

    def test_sized_to_one_slot_in_whole_shares(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("UTL", "Utilities", 1, price=50.0)]
        new = self._new(self._plan(rows, pos, st, acct=_acct(total=3200.0, cash=900.0)))
        self.assertEqual(new[0]["shares"], 7)               # slot 380 / 50
        self.assertEqual(new[0]["limit_price"], 50.0)
        self.assertEqual(new[0]["target_total"], 380.0)

    def test_a_share_over_a_slot_is_passed_over_for_the_next_name(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("BIG", "Utilities", 1, price=500.0),
                       self._cand("UTL", "Health", 2, price=50.0)]
        p = self._plan(rows, pos, st, acct=_acct(total=3200.0, cash=900.0))
        self.assertEqual([i["ticker"] for i in self._new(p)], ["UTL"])
        self.assertTrue(any(n.startswith("BIG: one share at 500.00 is more than a 380.00 slot")
                            for n in p["notes"]))
        self.assertFalse(any("settling" in n for n in p["notes"]))

    def test_a_share_over_a_slot_alone_leaves_the_slot_empty_and_says_why(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("BIG", "Utilities", 1, price=500.0)]
        p = self._plan(rows, pos, st, acct=_acct(total=3200.0, cash=900.0))
        self.assertFalse(self._new(p))
        empty = [n for n in p["notes"] if n.startswith("SLOT EMPTY")]
        self.assertEqual(len(empty), 1)
        self.assertIn("Passed over, one share more than a slot: BIG.", empty[0])

    def test_passing_over_does_not_use_up_an_empty_slot(self):
        rows, pos, st = self._book(["Tech"] * 6)          # two empty slots
        self.ranked = [self._cand("BIG", "Utilities", 1, price=500.0),
                       self._cand("UTL", "Health", 2, price=50.0),
                       self._cand("ENE", "Energy", 3, price=50.0)]
        p = self._plan(rows, pos, st, acct=_acct(total=3200.0, cash=1400.0))
        self.assertEqual(sorted(i["ticker"] for i in self._new(p)), ["ENE", "UTL"])

    def test_unsettled_cash_is_not_spent(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("UTL", "Utilities", 1, price=50.0)]
        acct = {"data": {"total_value": "3200", "cash": "900",
                         "buying_power": {"buying_power": "40.00"}}}
        p = self._plan(rows, pos, st, acct=acct)
        self.assertFalse(self._new(p))
        self.assertTrue(any("settling" in n for n in p["notes"]))

    def test_a_pending_new_buy_occupies_the_slot(self):
        rows, pos, st = self._book(["Tech"] * 7)
        self.ranked = [self._cand("UTL", "Utilities", 1)]
        pending = _orders({"id": "b", "symbol": "PEND", "side": "buy", "quantity": "5",
                           "price": "40"})
        self.assertFalse(self._new(self._plan(rows, pos, st, orders=pending)))

    def test_a_full_book_buys_nothing_new(self):
        rows, pos, st = self._book(["Tech"] * 8)
        self.ranked = [self._cand("UTL", "Utilities", 1)]
        self.assertFalse(self._new(self._plan(rows, pos, st)))


class TestRecentSales(unittest.TestCase):
    def test_broker_fills_and_state_both_count(self):
        fills = {"data": {"orders": [
            {"symbol": "NUTX", "side": "sell", "state": "filled",
             "last_transaction_at": "2026-09-14T19:00:00Z"},
            {"symbol": "OLD", "side": "sell", "state": "filled",
             "last_transaction_at": "2026-07-01T19:00:00Z"},
            {"symbol": "BUYS", "side": "buy", "state": "filled",
             "last_transaction_at": "2026-10-01T19:00:00Z"}]}}
        st = {"T": {"status": "closed", "closed_on": "2026-09-15"},
              "KEPT": {"status": "partial"}}
        got = av.recent_sales_from(fills, st, "2026-10-05")
        self.assertEqual(set(got), {"NUTX"})     # fills are the record when there are any

    def test_a_sale_placed_in_the_app_starts_no_cooldown(self):
        """GPOR, 2026-10-07: sold by hand at market. FRO and MCY likewise on 10-06."""
        fills = {"data": {"orders": [
            {"symbol": "GPOR", "side": "sell", "state": "filled", "placed_agent": "user",
             "last_transaction_at": "2026-10-07T15:10:28Z"},
            {"symbol": "KSPI", "side": "sell", "state": "filled", "placed_agent": "agentic",
             "last_transaction_at": "2026-10-07T15:10:28Z"}]}}
        # Reconcile will also have closed GPOR in the state file; that must not count either.
        st = {"GPOR": {"status": "closed", "closed_on": "2026-10-07"}}
        self.assertEqual(set(av.recent_sales_from(fills, st, "2026-10-07")), {"KSPI"})

    def test_a_cancelled_pending_buy_starts_no_cooldown(self):
        """EVER: closed by reconcile after the user cancelled the buy; buyable again."""
        st = {"EVER": {"status": "closed", "closed_on": "2026-10-06"}}
        self.assertEqual(av.recent_sales_from({"data": {"orders": []}}, st, "2026-10-07"), {})

    def test_without_fill_history_the_state_file_is_the_fallback(self):
        st = {"T": {"status": "closed", "closed_on": "2026-09-15"}}
        self.assertEqual(set(av.recent_sales_from(None, st, "2026-10-05")), {"T"})

    def test_spendable_is_the_lesser_of_cash_and_buying_power(self):
        a = av.account_from({"data": {"total_value": "3200", "cash": "900",
                                      "buying_power": {"buying_power": "40"}}})
        self.assertEqual(a["spendable"], 40.0)
        self.assertEqual(av.account_from(_acct())["spendable"], 400.0)


class TestGuardrails(unittest.TestCase):
    def test_stale_snapshot_refuses(self):
        p = av.plan([_row("ABC", 100.0, 10.0)], "2026-09-01", _state(),
                    av.positions_from(_pos(ABC=(4, 100.0))),
                    av.open_orders_from(_orders()), av.account_from(_acct()),
                    run_date="2026-10-05")
        self.assertTrue(any("refusing to trade" in r for r in p["refusals"]))

    def test_future_snapshot_refuses(self):
        p = av.plan([_row("ABC", 100.0, 10.0)], "2026-10-09", _state(),
                    av.positions_from(_pos(ABC=(4, 100.0))),
                    av.open_orders_from(_orders()), av.account_from(_acct()),
                    run_date="2026-10-05")
        self.assertTrue(p["refusals"])

    def test_exits_do_not_count_against_the_buy_ceiling(self):
        """Nine holdings with no exit: nine sells, and the plan still runs."""
        rows, pos = [], {}
        for t in ("AA", "BB", "CC", "DD", "EE", "FF", "GG", "HH", "II"):
            rows.append(_row(t, 100.0, 10.0))
            pos[t] = (1, 100.0)
        st = {t: {"ticker": t, "target_total": 100.0} for t in pos}
        p = _plan(rows, st, _pos(**pos), _orders(), _acct())
        self.assertEqual(p["refusals"], [])
        self.assertEqual(sum(i["action"] == "place_sell" for i in p["items"]), 9)

    def test_the_exit_ceiling_still_refuses_a_runaway(self):
        real = av.MAX_EXIT_ORDERS_PER_RUN
        av.MAX_EXIT_ORDERS_PER_RUN = 2
        self.addCleanup(lambda: setattr(av, "MAX_EXIT_ORDERS_PER_RUN", real))
        rows, pos = [], {}
        for t in ("AA", "BB", "CC"):
            rows.append(_row(t, 100.0, 10.0))
            pos[t] = (1, 100.0)
        st = {t: {"ticker": t, "target_total": 100.0} for t in pos}
        p = _plan(rows, st, _pos(**pos), _orders(), _acct())
        self.assertTrue(any("sells and cancels" in r for r in p["refusals"]))

    def test_plan_hash_changes_when_an_item_changes(self):
        base = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                     _orders(), _acct())
        tampered = dict(base)
        tampered["items"] = [dict(base["items"][0], limit_price=1.0)]
        self.assertNotEqual(av.plan_hash(base), av.plan_hash(tampered))

    def test_ref_ids_are_stable_across_runs_and_unique_per_order(self):
        a = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(), _acct())
        b = _plan([_row("ABC", 100.0, 10.0)], _state(), _pos(ABC=(4, 100.0)),
                  _orders(), _acct())
        self.assertEqual(a["items"][0]["ref_id"], b["items"][0]["ref_id"])
        c = _plan([_row("ABC", 90.0, 9.0)], _state(), _pos(ABC=(2, 100.0)),
                  _orders(), _acct())
        ids = {i["ref_id"] for i in c["items"]}
        self.assertEqual(len(ids), len([i for i in c["items"] if "ref_id" in i]))

    def test_names_outside_the_universe_are_never_ranked(self):
        from unittest import mock
        rows = [{"ticker": "IN"}, {"ticker": "OUT", "outside_universe": True}]
        with mock.patch.object(av.us, "screen", side_effect=lambda r, a, **k: {"candidates": r}), \
                mock.patch.object(av.us, "apply_tradability", side_effect=lambda r: r), \
                mock.patch.object(av.us, "sector_strength", return_value={}), \
                mock.patch.object(av.us, "rank", side_effect=lambda r, s: r):
            self.assertEqual([r["ticker"] for r in av._ranked_candidates(rows, "x")], ["IN"])

    def test_ref_ids_are_uuids(self):
        # 2026-10-14: the broker rejected 'ref_id must be a UUID (got "20261014-parr-...")'.
        import uuid
        rid = av._ref_id("2026-10-14", "PARR", "new", 88.67)
        self.assertEqual(str(uuid.UUID(rid)), rid)
        self.assertEqual(rid, av._ref_id("2026-10-14", "PARR", "new", 88.67))
        self.assertNotEqual(rid, av._ref_id("2026-10-14", "PARR", "new", 88.68))


if __name__ == "__main__":
    unittest.main()
