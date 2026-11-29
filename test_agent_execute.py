#!/usr/bin/env python3
"""Tests for agent_execute: every one of these is a refusal that must hold.

The executor's value is entirely in what it declines to send. A test suite that mostly
proved it can place an order would be testing the easy half.
"""

import unittest

import agent_execute as ex
import agent_value as av


def _pos(**kw):
    return av.positions_from({"data": {"positions": [
        {"symbol": t, "quantity": "%f" % q, "average_buy_price": "%f" % a}
        for t, (q, a) in kw.items()]}})


def _orders(*os_):
    return av.open_orders_from({"data": {"orders": [
        dict({"state": "confirmed"}, **o) for o in os_]}})


def _sell_order(sym, qty, price, oid):
    return {"id": oid, "symbol": sym, "side": "sell", "quantity": "%f" % qty,
            "price": "%f" % price, "state": "confirmed"}


def _plan(items, day="2026-10-05", version=av.PLAN_VERSION, refusals=None):
    p = {"plan_version": version, "generated_for": day, "snapshot": "2026-10-05",
         "snapshot_age_days": 0, "account_value": 3281.5, "cash": 426.5, "slot": 410.19,
         "items": items, "notes": [], "refusals": refusals or []}
    p["plan_hash"] = av.plan_hash(p)
    return p


def _buy(tkr="HRTG", shares=1, price=33.49, ref="r1"):
    return {"action": "place_buy", "ticker": tkr, "shares": shares, "limit_price": price,
            "time_in_force": "gtc", "rule": "top-up", "ref_id": ref}


def _sell(tkr="HRTG", shares=11, price=64.8, ref="r2"):
    return {"action": "place_sell", "ticker": tkr, "shares": shares, "limit_price": price,
            "time_in_force": "gtc", "rule": "exit", "ref_id": ref}


POS = _pos(HRTG=(11, 34.57), FRO=(4, 46.13))
ORD = _orders(_sell_order("FRO", 4, 63.52, "fro-1"))
ACCT = "123456789"


def _val(plan, positions=POS, orders=ORD, today="2026-10-05"):
    return ex.validate(plan, positions, orders, ACCT, today=today)


def _trim(shares=2, price=40.0):
    return {"action": "place_sell", "ticker": "HRTG", "shares": shares, "limit_price": price,
            "time_in_force": "gfd", "reason": "trim", "rule": "trim", "ref_id": "t1"}


class TestItAccepts(unittest.TestCase):
    def test_a_trim_beside_an_exit_on_the_rest(self):
        self.assertEqual(len(_val(_plan([_trim(), _sell(shares=9)]))), 2)

    def test_exits_do_not_use_the_buy_ceiling(self):
        """Eight buys plus an exit and a cancel: allowed since 2026-10-07."""
        items = [_buy(ref="r%d" % i) for i in range(8)] + [
            _sell(ref="s1"), {"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}]
        self.assertEqual(len(_val(_plan(items))), 10)

    def test_a_clean_topup_and_exit(self):
        items = _val(_plan([_buy(), _sell()]))
        self.assertEqual(len(items), 2)

    def test_cancel_naming_a_real_open_sell(self):
        items = _val(_plan([{"action": "cancel", "ticker": "FRO", "order_id": "fro-1",
                             "rule": "reprice"}]))
        self.assertEqual(len(items), 1)

    def test_tool_args_are_the_broker_shape(self):
        args = ex.tool_args(_buy(), ACCT)
        self.assertEqual(args["symbol"], "HRTG")
        self.assertEqual(args["side"], "buy")
        self.assertEqual(args["type"], "limit")
        self.assertEqual(args["quantity"], "1")
        self.assertEqual(args["limit_price"], "33.49")
        self.assertEqual(args["time_in_force"], "gtc")
        self.assertEqual(args["ref_id"], "r1")


class TestItRefuses(unittest.TestCase):
    def setUp(self):
        # These cases are written around an eight-slot book (seven held = one empty); they
        # test the slot logic, not the live slot count.
        real = av.SLOTS
        av.SLOTS = 8
        self.addCleanup(lambda: setattr(av, "SLOTS", real))

    def _refuses(self, plan, fragment, **kw):
        with self.assertRaises(ex.Refused) as c:
            _val(plan, **kw)
        self.assertIn(fragment, str(c.exception))

    def test_any_refusal_in_the_plan_stops_everything(self):
        self._refuses(_plan([_buy()], refusals=["snapshot is stale"]), "refusal")

    def test_edited_plan_fails_the_hash(self):
        p = _plan([_buy()])
        p["items"][0]["limit_price"] = 3349.0        # someone moved the decimal point
        self._refuses(p, "edited")

    def test_yesterdays_plan_is_not_placed_today(self):
        self._refuses(_plan([_buy()], day="2026-10-04"), "yesterday")

    def test_unknown_plan_version(self):
        self._refuses(_plan([_buy()], version=99), "plan_version")

    def test_unmarked_buy_in_a_ticker_not_held(self):
        self._refuses(_plan([_buy(tkr="SLDE")]), "not marked as a new position")

    def test_new_position_in_a_free_slot_is_accepted(self):
        items = _val(_plan([dict(_buy(tkr="SLDE"), new_position=True)]))
        self.assertEqual(len(items), 1)

    def test_new_positions_beyond_the_free_slots_are_refused(self):
        full = _pos(**{"T%d" % i: (1, 10.0) for i in range(8)})
        self._refuses(_plan([dict(_buy(tkr="SLDE"), new_position=True)]), "free slot",
                      positions=full)

    def test_a_pending_new_buy_counts_against_free_slots(self):
        seven = _pos(**{"T%d" % i: (1, 10.0) for i in range(7)})
        pending = _orders({"id": "b", "symbol": "PEND", "side": "buy", "quantity": "1",
                           "price": "10"})
        self._refuses(_plan([dict(_buy(tkr="SLDE"), new_position=True)]), "free slot",
                      positions=seven, orders=pending)

    def test_a_new_position_already_held_is_refused(self):
        self._refuses(_plan([dict(_buy(), new_position=True)]), "already held")

    def test_a_second_buy_for_a_pending_name_is_refused(self):
        pending = _orders({"id": "b", "symbol": "SLDE", "side": "buy", "quantity": "1",
                           "price": "10"})
        self._refuses(_plan([dict(_buy(tkr="SLDE"), new_position=True)]), "already has a buy",
                      orders=pending)

    def test_thesis_break_sale_is_a_day_order(self):
        sale = dict(_sell(), time_in_force="gfd", reason="thesis_break")
        self.assertEqual(len(_val(_plan([sale]))), 1)

    def test_thesis_break_sale_as_gtc_is_refused(self):
        self._refuses(_plan([dict(_sell(), reason="thesis_break")]), "expected gfd")

    def test_a_cash_deal_exit_is_gtc_and_accepted(self):
        self.assertEqual(len(_val(_plan([dict(_sell(), reason="deal")]))), 1)

    def test_a_day_order_without_a_break_is_refused(self):
        self._refuses(_plan([dict(_sell(), time_in_force="gfd")]), "expected gtc")

    def test_sell_that_is_not_the_whole_position(self):
        self._refuses(_plan([_sell(shares=5)]), "whole")

    def test_a_trim_needs_an_exit_on_exactly_the_rest(self):
        self._refuses(_plan([_trim()]), "no exit beside it")
        self._refuses(_plan([_trim(), _sell(shares=11)]), "whole")
        self._refuses(_plan([_trim(), _sell(shares=8)]), "whole")

    def test_a_trim_leaves_a_position(self):
        self._refuses(_plan([_trim(shares=11), _sell(shares=1)]), "a trim leaves a position")

    def test_a_trim_must_be_a_day_order(self):
        self._refuses(_plan([dict(_trim(), time_in_force="gtc"), _sell(shares=9)]),
                      "expected gfd")

    def test_sell_in_a_ticker_not_held(self):
        self._refuses(_plan([_sell(tkr="XYZ", shares=1)]), "does not hold")

    def test_buy_above_the_notional_ceiling(self):
        self._refuses(_plan([_buy(shares=20, price=100.0)]), "ceiling")

    def test_the_ceiling_grows_with_the_broker_account(self):
        """2026-11-11: a fixed $600 against a ~$563 slot would refuse the run after a deposit."""
        from unittest import mock
        with mock.patch.object(av, "SLOTS", 25), mock.patch.object(av, "CASH_TARGET_PCT", 5.0):
            self._ceiling_cases()

    def _ceiling_cases(self):
        self.assertEqual(ex.notional_ceiling(None), 600.0)
        self.assertEqual(ex.notional_ceiling(10000.0), 600.0)          # slot 380: floor holds
        self.assertEqual(ex.notional_ceiling(17576.0), 801.47)         # slot 667.89 x 1.2
        buy = _plan([_buy(shares=6, price=105.97)])                     # AXS at $636
        self._refuses(buy, "ceiling")
        self.assertEqual(len(ex.validate(buy, POS, ORD, ACCT, today="2026-10-05",
                                         account_value=17576.0)), 1)

    def test_a_full_exit_above_the_ceiling_is_still_allowed(self):
        """The ceiling guards cash spent. HRTG's whole position exits at 712.80 by design."""
        items = _val(_plan([_sell(shares=11, price=64.80)]))
        self.assertEqual(len(items), 1)

    def test_fractional_shares(self):
        self._refuses(_plan([_buy(shares=1.5)]), "non-whole")

    def test_zero_or_negative_price(self):
        self._refuses(_plan([_buy(price=0)]), "invalid limit price")

    def test_day_order_is_refused(self):
        p = _plan([dict(_buy(), time_in_force="gfd")])
        self._refuses(p, "expected gtc")

    def test_duplicate_ref_ids(self):
        self._refuses(_plan([_buy(ref="same"), _sell(ref="same")]), "duplicate ref_id")

    def test_missing_ref_id(self):
        p = _plan([{k: v for k, v in _buy().items() if k != "ref_id"}])
        self._refuses(p, "no ref_id")

    def test_cancel_of_an_order_the_broker_does_not_have(self):
        self._refuses(_plan([{"action": "cancel", "ticker": "FRO", "order_id": "ghost"}]),
                      "not an open sell")

    def test_cancel_of_a_held_names_top_up_passes(self):
        orders = _orders(_sell_order("FRO", 4, 63.52, "fro-1"),
                         dict(_sell_order("HRTG", 1, 33.0, "tu-1"), side="buy"))
        items = _val(_plan([{"action": "cancel", "ticker": "HRTG", "order_id": "tu-1"}]),
                     orders=orders)
        self.assertEqual(len(items), 1)

    def test_cancel_of_a_pending_new_position_is_refused(self):
        orders = _orders(dict(_sell_order("NEW", 3, 20.0, "nb-1"), side="buy"))
        self._refuses(_plan([{"action": "cancel", "ticker": "NEW", "order_id": "nb-1"}]),
                      "not an open sell", orders=orders)

    def test_too_many_buys(self):
        items = [_buy(ref="r%d" % i) for i in range(11)]
        self._refuses(_plan(items), "11 buys, above the 10-buy ceiling")

    def test_too_many_sells_and_cancels(self):
        real = ex.MAX_EXIT_ORDERS
        ex.MAX_EXIT_ORDERS = 1
        self.addCleanup(lambda: setattr(ex, "MAX_EXIT_ORDERS", real))
        items = [_sell(ref="s1"), {"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}]
        self._refuses(_plan(items), "sells and cancels")

    def test_unknown_action(self):
        self._refuses(_plan([{"action": "short_the_market", "ticker": "HRTG"}]),
                      "unknown action")


class TestExecutionShape(unittest.TestCase):
    def test_allowlist_covers_every_action_and_nothing_else(self):
        for act in ex.ALLOWED_ACTIONS:
            self.assertIn(act, ex.TOOLS)
        for name in ex.TOOLS.values():
            self.assertTrue(name.startswith(ex.MCP_PREFIX), name)

    def test_the_paybox_connector_is_never_named(self):
        """PayBox shares the session and moves money; only Robinhood tools are listed."""
        for name in ex.TOOLS.values():
            self.assertNotIn("PayBox", name)
            self.assertIn("robinhood", name.lower())

    def test_a_renamed_connector_is_a_flag_not_a_patch(self):
        t = ex.tools("mcp__other_robinhood__")
        self.assertEqual(t["cancel"], "mcp__other_robinhood__cancel_equity_order")

    def test_a_break_sale_is_sent_as_a_day_order(self):
        sale = dict(_sell(), time_in_force="gfd", reason="thesis_break")
        self.assertEqual(ex.tool_args(sale, ACCT)["time_in_force"], "gfd")

    def test_cancel_args_carry_no_order_fields(self):
        args = ex.tool_args({"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}, ACCT)
        self.assertEqual(set(args), {"account_number", "order_id"})


# --- verification: nothing sent is believed until the broker lists it ------------------------

def _broker(ref, sym="HRTG", side="buy", qty="1.000000", price="33.490000",
            state="confirmed", oid="o-1"):
    return {"id": oid, "ref_id": ref, "symbol": sym, "side": side, "quantity": qty,
            "price": price, "state": state}


class TestCheckPlaced(unittest.TestCase):
    def test_found_and_matching(self):
        self.assertIsNone(ex.check_placed(_buy(), [_broker("r1")]))

    def test_a_rewritten_ref_is_matched_by_what_the_order_is(self):
        # 2026-10-14: sent cdd61431-..., the broker listed 01a13c52-...
        o = dict(_broker("01a13c52"), placed_agent="agentic",
                 created_at="2026-10-14T21:30:25.441166Z")
        self.assertIsNone(ex.check_placed(_buy(ref="cdd61431"), [o], "2026-10-14T21:29:00"))
        # ...but not an older order, a hand-placed one, or a different price
        self.assertIsNotNone(ex.check_placed(_buy(ref="cdd61431"), [o], "2026-10-14T22:00:00"))
        self.assertIsNotNone(ex.check_placed(_buy(ref="cdd61431"),
                                             [dict(o, placed_agent="user")], None))
        self.assertIsNotNone(ex.check_placed(_buy(ref="cdd61431", price=33.0), [o], None))

    def test_missing_order_is_a_problem(self):
        self.assertIn("not found", ex.check_placed(_buy(), [_broker("other")]))

    def test_rejected_order_is_a_problem(self):
        self.assertIn("rejected", ex.check_placed(_buy(), [_broker("r1", state="rejected")]))

    def test_a_filled_order_counts_as_sent(self):
        self.assertIsNone(ex.check_placed(_buy(), [_broker("r1", state="filled")]))

    def test_wrong_price_is_caught(self):
        self.assertIn("price", ex.check_placed(_buy(), [_broker("r1", price="35.00")]))

    def test_wrong_quantity_is_caught(self):
        self.assertIn("quantity", ex.check_placed(_buy(), [_broker("r1", qty="10.0")]))

    def test_wrong_side_is_caught(self):
        self.assertIn("side", ex.check_placed(_buy(), [_broker("r1", side="sell")]))


class TestCheckCancelled(unittest.TestCase):
    CANCEL = {"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}

    def test_cancelled_is_done(self):
        self.assertIsNone(ex.check_cancelled(self.CANCEL, {"state": "cancelled"}))

    def test_still_working_is_not_done(self):
        self.assertIn("still confirmed",
                      ex.check_cancelled(self.CANCEL, {"state": "confirmed"}))

    def test_a_fill_that_raced_the_cancel_is_named(self):
        self.assertIn("filled before",
                      ex.check_cancelled(self.CANCEL, {"state": "filled"}))

    def test_vanished_order(self):
        self.assertIn("not found", ex.check_cancelled(self.CANCEL, None))


class TestPoll(unittest.TestCase):
    def test_succeeds_once_the_order_appears(self):
        answers = iter(["not found", "not found", None])
        self.assertIsNone(ex.poll(lambda: next(answers), tries=5, sleep=lambda s: None))

    def test_gives_up_with_the_last_problem(self):
        self.assertEqual(ex.poll(lambda: "not found", tries=3, sleep=lambda s: None),
                         "not found")

    def test_a_failed_lookup_is_unproven_not_proven(self):
        def boom():
            raise RuntimeError("timeout")
        self.assertIn("could not ask", ex.poll(boom, tries=2, sleep=lambda s: None))


class TestRunLive(unittest.TestCase):
    def _run(self, items, broker_orders, by_id=None, log=None):
        sent = []
        return sent, ex.run_live(
            items, ACCT, tool_map=ex.TOOLS,
            place=lambda it: sent.append(it["action"] + " " + it["ticker"]) or
                             {"ticker": it["ticker"], "action": it["action"]},
            recent=lambda: broker_orders,
            one=lambda oid: (by_id or {}).get(oid),
            sleep=lambda s: None, log=log or (lambda m: None))

    def test_everything_confirmed(self):
        sent, (results, problems) = self._run([_buy()], [_broker("r1")])
        self.assertEqual(problems, [])
        self.assertTrue(results[0]["verified"])

    def test_a_missing_order_fails_and_stops_the_run(self):
        sent, (results, problems) = self._run(
            [_buy(ref="r1"), _sell(ref="r2")], [_broker("r2", sym="HRTG", side="sell")])
        self.assertEqual(len(problems), 1)
        self.assertIn("not found", problems[0]["problem"])
        # retried with the same ref, then given up on; the sell after it was never sent
        self.assertEqual(sent, ["place_buy HRTG"] * ex.SEND_ATTEMPTS)

    def test_a_reprice_waits_for_the_cancel_before_placing(self):
        cancel = {"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}
        sell = _sell(tkr="FRO", shares=4, price=67.0, ref="r9")
        sent, (results, problems) = self._run(
            [cancel, sell],
            [_broker("r9", sym="FRO", side="sell", qty="4.0", price="67.00")],
            by_id={"fro-1": {"state": "cancelled"}})
        self.assertEqual(problems, [])
        self.assertEqual(sent, ["cancel FRO", "place_sell FRO"])

    def test_a_cancel_that_never_lands_blocks_the_replacement(self):
        """Placing the new sell while the old one holds the shares is rejected outright."""
        cancel = {"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}
        sell = _sell(tkr="FRO", shares=4, price=67.0, ref="r9")
        sent, (results, problems) = self._run(
            [cancel, sell], [], by_id={"fro-1": {"state": "confirmed"}})
        self.assertEqual(sent, ["cancel FRO"] * ex.SEND_ATTEMPTS)   # never the new sell
        self.assertIn("still confirmed", problems[0]["problem"])

    def test_a_fill_that_beat_the_cancel_stops_the_replacement(self):
        cancel = {"action": "cancel", "ticker": "FRO", "order_id": "fro-1"}
        sell = _sell(tkr="FRO", shares=4, price=67.0, ref="r9")
        sent, (results, problems) = self._run(
            [cancel, sell], [], by_id={"fro-1": {"state": "filled"}})
        self.assertEqual(sent, ["cancel FRO"])
        self.assertIn("filled before", problems[0]["problem"])


class TestResend(unittest.TestCase):
    def test_an_absent_order_is_sent_again_with_the_same_ref(self):
        """The first session had no connector and sent nothing; the second one lands."""
        sent, views = [], iter([[], [], [], [], [], [], [_broker("r1")]])
        results, problems = ex.run_live(
            [_buy()], ACCT, tool_map=ex.TOOLS,
            place=lambda it: sent.append(it["ref_id"]) or {"ticker": it["ticker"],
                                                           "action": it["action"]},
            recent=lambda: next(views), one=lambda oid: None,
            sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(problems, [])
        self.assertEqual(sent, ["r1", "r1"])          # same ref: the broker dedupes

    def test_a_rejection_is_not_argued_with(self):
        sent = []
        results, problems = ex.run_live(
            [_buy()], ACCT, tool_map=ex.TOOLS,
            place=lambda it: sent.append(1) or {"ticker": it["ticker"],
                                                "action": it["action"]},
            recent=lambda: [_broker("r1", state="rejected")], one=lambda oid: None,
            sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(len(sent), 1)
        self.assertIn("rejected", problems[0]["problem"])

    def test_a_worded_rejection_is_reported_and_not_resent(self):
        # 2026-10-14: the reply was the broker's refusal, not an order.
        sent = []
        results, problems = ex.run_live(
            [_buy()], ACCT, tool_map=ex.TOOLS,
            place=lambda it: sent.append(1) or {
                "ticker": it["ticker"], "action": it["action"],
                "stdout": 'ref_id must be a UUID (got "20261014-parr-d889b609cba82513")'},
            recent=lambda: [], one=lambda oid: None,
            sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(len(sent), 1)
        self.assertIn("broker rejected it: ref_id must be a UUID", problems[0]["problem"])

    def test_an_error_worded_reply_with_the_order_placed_is_fine(self):
        results, problems = ex.run_live(
            [_buy()], ACCT, tool_map=ex.TOOLS,
            place=lambda it: {"ticker": it["ticker"], "action": it["action"],
                              "stdout": "There was an error formatting the reply"},
            recent=lambda: [_broker("r1")], one=lambda oid: None,
            sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(problems, [])

    def test_a_409_for_an_order_that_did_land_is_a_success(self):
        landed = dict(_broker("broker-own-ref"), placed_agent="agentic",
                      created_at="2999-01-01T00:00:00Z")
        results, problems = ex.run_live(
            [_buy()], ACCT, tool_map=ex.TOOLS,
            place=lambda it: {"ticker": it["ticker"], "action": it["action"],
                              "stdout": 'API error 409: {"detail":"Reference ID must be '
                                        'unique."}'},
            recent=lambda: [landed], one=lambda oid: None,
            sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(problems, [])

    def test_gives_up_after_three_sends(self):
        sent = []
        results, problems = ex.run_live(
            [_buy()], ACCT, tool_map=ex.TOOLS,
            place=lambda it: sent.append(1) or {"ticker": it["ticker"],
                                                "action": it["action"]},
            recent=lambda: [], one=lambda oid: None,
            sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(len(sent), ex.SEND_ATTEMPTS)
        self.assertIn("not found", problems[0]["problem"])


class TestFailsLoudly(unittest.TestCase):
    def test_unverified_exit_code_differs_from_a_refusal(self):
        self.assertNotEqual(ex.EXIT_UNVERIFIED, 2)
        self.assertNotEqual(ex.EXIT_UNVERIFIED, 0)


if __name__ == "__main__":
    unittest.main()
