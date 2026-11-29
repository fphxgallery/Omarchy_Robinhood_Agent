#!/usr/bin/env python3
"""Tests for portfolio_reconcile: the broker owns facts, the state file owns intent."""

import json
import os
import tempfile
import unittest

import portfolio_reconcile as rec


def _state(**over):
    s = {
        "STNG": {"ticker": "STNG", "strategy": "value", "source": "value_screener",
                 "status": "partial", "shares": 5, "avg_price": 77.63,
                 "target_total": 543.07, "deployed": 388.15, "remaining": 154.92,
                 "note": "why it was bought"},
        "PAA": {"ticker": "PAA", "strategy": "value", "source": "user_directed",
                "status": "partial", "shares": 14, "avg_price": 24.7499,
                "target_total": 549.23, "deployed": 346.5, "remaining": 202.7,
                "note": "user directed"},
    }
    s.update(over)
    return s


def _pos(**kw):
    """Robinhood-shaped positions payload from {ticker: (qty, avg)}."""
    return {"data": {"positions": [
        {"symbol": t, "quantity": "%f" % q, "average_buy_price": "%f" % a}
        for t, (q, a) in kw.items()]}}


class TestBackupPruning(unittest.TestCase):
    def test_daily_then_weekly_then_monthly(self):
        import datetime
        d = tempfile.mkdtemp()
        path = os.path.join(d, "state_value.json")
        open(path, "w").write("{}")
        today = datetime.date(2026, 11, 13)
        made = []
        for back in range(0, 140):
            day = today - datetime.timedelta(days=back)
            if day.weekday() < 5:
                for kind in (".bak-", ".bak-intent-"):
                    n = "state_value.json%s%s-150000" % (kind, day.strftime("%Y%m%d"))
                    open(os.path.join(d, n), "w").write("{}")
                    made.append(n)
        open(os.path.join(d, "state_value.json.bak-20261001-x"), "w").write("{}")  # not ours
        gone = rec.prune_backups(path, today)
        left = sorted(set(os.listdir(d)) - {"state_value.json", "state_value.json.bak-20261001-x"})
        plain = [n for n in left if ".bak-intent-" not in n]
        days = sorted(n.split(".bak-")[1][:8] for n in plain)
        recent = [x for x in days if x >= "20261031"]
        self.assertEqual(len(recent), 10)                     # every weekday of the last 14 days
        older = [datetime.datetime.strptime(x, "%Y%m%d").date() for x in days if x < "20261031"]
        weeks = [x.isocalendar()[:2] for x in older if (today - x).days < 90]
        self.assertEqual(len(weeks), len(set(weeks)))         # one per week
        self.assertTrue(all(x.weekday() == 4 for x in older if (today - x).days < 90))  # Friday
        months = [(x.year, x.month) for x in older if (today - x).days >= 90]
        self.assertEqual(len(months), len(set(months)))       # one per month
        self.assertEqual(len(made), len(gone) + len(left))
        self.assertIn("state_value.json.bak-20261001-x", os.listdir(d))
        self.assertEqual(len([n for n in left if ".bak-intent-" in n]), len(plain))

    def test_save_state_prunes_and_never_fails_on_a_missing_dir(self):
        self.assertEqual(rec.prune_backups("/nonexistent/state_value.json"), [])


class TestFactsVsIntent(unittest.TestCase):
    def test_broker_wins_on_share_count(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(3, 77.63),
                                                             PAA=(14, 24.7499))))
        self.assertEqual(r["state"]["STNG"]["shares"], 3)
        self.assertEqual(len(r["drifted"]), 1)
        self.assertEqual(r["drifted"][0]["changed"]["shares"], (5, 3))

    def test_intent_survives_a_fact_correction(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(3, 77.63),
                                                             PAA=(14, 24.7499))))
        s = r["state"]["STNG"]
        self.assertEqual(s["strategy"], "value")
        self.assertEqual(s["source"], "value_screener")
        self.assertEqual(s["target_total"], 543.07)
        self.assertIn("why it was bought", s["note"])

    def test_deployed_and_remaining_are_recomputed(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(3, 77.63),
                                                             PAA=(14, 24.7499))))
        s = r["state"]["STNG"]
        self.assertEqual(s["deployed"], round(3 * 77.63, 2))
        self.assertEqual(s["remaining"], round(543.07 - 3 * 77.63, 2))

    def test_remaining_never_goes_negative(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(100, 77.63),
                                                             PAA=(14, 24.7499))))
        self.assertEqual(r["state"]["STNG"]["remaining"], 0.0)

    def test_no_drift_reports_clean(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(5, 77.63),
                                                             PAA=(14, 24.7499))))
        self.assertEqual(r["drifted"], [])
        self.assertEqual(sorted(r["clean"]), ["PAA", "STNG"])


class TestClosing(unittest.TestCase):
    def test_a_sold_position_is_closed_not_deleted(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(PAA=(14, 24.7499))))
        self.assertIn("STNG", r["state"])                  # the record survives
        self.assertEqual(r["state"]["STNG"]["status"], "closed")
        self.assertEqual(r["state"]["STNG"]["shares"], 0)
        self.assertEqual(r["closed"][0]["was_shares"], 5)

    def test_closing_keeps_the_note_and_appends_to_it(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(PAA=(14, 24.7499))))
        note = r["state"]["STNG"]["note"]
        self.assertIn("why it was bought", note)           # the part worth keeping
        self.assertIn("no longer held at the broker", note)

    def test_closing_is_idempotent(self):
        one = rec.reconcile(_state(), rec._positions_from(_pos(PAA=(14, 24.7499))))
        two = rec.reconcile(one["state"], rec._positions_from(_pos(PAA=(14, 24.7499))))
        self.assertEqual(two["closed"], [])
        self.assertIn("STNG", two["clean"])

    def test_a_repurchase_reopens_a_closed_record(self):
        one = rec.reconcile(_state(), rec._positions_from(_pos(PAA=(14, 24.7499))))
        two = rec.reconcile(one["state"],
                            rec._positions_from(_pos(STNG=(5, 80.0), PAA=(14, 24.7499))))
        self.assertEqual(two["state"]["STNG"]["status"], "partial")
        self.assertNotIn("closed_on", two["state"]["STNG"])
        self.assertEqual(two["state"]["STNG"]["strategy"], "value")   # intent came back


class TestUntracked(unittest.TestCase):
    def test_an_unknown_holding_is_recorded(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(
            STNG=(5, 77.63), PAA=(14, 24.7499), NVDA=(2, 500.0))))
        self.assertEqual(r["state"]["NVDA"]["status"], "untracked")
        self.assertEqual(r["opened"][0]["ticker"], "NVDA")

    def test_strategy_is_never_guessed_for_an_unknown_holding(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(
            STNG=(5, 77.63), PAA=(14, 24.7499), NVDA=(2, 500.0))))
        n = r["state"]["NVDA"]
        self.assertIsNone(n["strategy"])
        self.assertIsNone(n["target_total"])
        self.assertIsNone(n["remaining"])


class TestPendingOrders(unittest.TestCase):
    ORDERS = {"data": {"orders": [
        {"id": "abc", "symbol": "PAA", "side": "sell", "state": "confirmed",
         "quantity": "14.000000", "price": "25.990000"},
        {"id": "old", "symbol": "STNG", "side": "sell", "state": "cancelled",
         "quantity": "5.000000", "price": "80.000000"},
        {"id": "buy", "symbol": "STNG", "side": "buy", "state": "confirmed",
         "quantity": "5.000000", "price": "70.000000"},
    ]}}

    def test_an_open_sell_is_recorded(self):
        r = rec.reconcile(_state(),
                          rec._positions_from(_pos(STNG=(5, 77.63), PAA=(14, 24.7499))),
                          rec._open_orders_from(self.ORDERS))
        self.assertEqual(r["state"]["PAA"]["pending_order_id"], "abc")
        self.assertEqual(r["state"]["PAA"]["pending_price"], 25.99)

    def test_a_cancelled_order_is_not_recorded_as_pending(self):
        # This asserted that a BUY was skipped too, which was the bug, not the spec:
        # STNG's live buy leg is recorded now and only the cancelled sell is dropped.
        r = rec.reconcile(_state(),
                          rec._positions_from(_pos(STNG=(5, 77.63), PAA=(14, 24.7499))),
                          rec._open_orders_from(self.ORDERS))
        self.assertEqual(r["state"]["STNG"]["pending_order_id"], "buy")
        self.assertNotEqual(r["state"]["STNG"]["pending_order_id"], "old")

    def test_a_vanished_order_is_cleared(self):
        st = _state()
        st["PAA"]["pending_order_id"] = "gone"
        st["PAA"]["pending_price"] = 99.0
        r = rec.reconcile(st, rec._positions_from(_pos(STNG=(5, 77.63),
                                                       PAA=(14, 24.7499))), {})
        self.assertNotIn("pending_order_id", r["state"]["PAA"])


class TestPayloadShapes(unittest.TestCase):
    ROWS = [{"symbol": "STNG", "quantity": "5.000000", "average_buy_price": "77.630000"}]

    def test_envelope_bare_dict_and_list_all_parse_the_same(self):
        a = rec._positions_from({"data": {"positions": self.ROWS}})
        b = rec._positions_from({"positions": self.ROWS})
        c = rec._positions_from(self.ROWS)
        self.assertEqual(a, b)
        self.assertEqual(b, c)
        self.assertEqual(a["STNG"], {"shares": 5, "avg_price": 77.63})

    def test_an_unrecognised_shape_raises_rather_than_looking_empty(self):
        # The failure that matters: a shape this cannot read must not read as "no
        # holdings", which reconcile would act on by closing every position.
        with self.assertRaises(ValueError):
            rec._positions_from({"something": "else"})

    def test_a_zero_quantity_row_is_not_a_holding(self):
        p = rec._positions_from([{"symbol": "X", "quantity": "0.000000",
                                  "average_buy_price": "1.0"}])
        self.assertEqual(p, {})


class TestWriting(unittest.TestCase):
    def test_save_backs_up_and_writes_atomically(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "state.json")
        with open(path, "w") as fh:
            json.dump(_state(), fh)
        backup = rec.save_state({"NEW": {"ticker": "NEW"}}, path)
        self.assertTrue(os.path.exists(backup))
        self.assertEqual(json.load(open(backup))["STNG"]["shares"], 5)
        self.assertEqual(list(json.load(open(path))), ["NEW"])
        self.assertFalse(os.path.exists(path + ".tmp"))


class TestPendingNewPositions(unittest.TestCase):
    """A new position the agent ordered after the close and that has not filled yet."""

    def _pending(self):
        return {"SLDE": {"ticker": "SLDE", "strategy": "value", "status": "pending",
                         "target_total": 410.0, "source": "agent_replacement",
                         "note": "why it was chosen"}}

    def test_kept_while_its_buy_is_working(self):
        orders = {"SLDE": {"pending_order_id": "b1", "pending_price": 23.55,
                           "pending_shares": 17.0, "pending_side": "buy"}}
        r = rec.reconcile(self._pending(), {}, orders)
        self.assertEqual(r["state"]["SLDE"]["status"], "pending")
        self.assertEqual(r["state"]["SLDE"]["pending_order_id"], "b1")
        self.assertEqual(r["state"]["SLDE"]["note"], "why it was chosen")

    def test_closed_once_its_buy_is_gone_and_nothing_filled(self):
        r = rec.reconcile(self._pending(), {}, {})
        self.assertEqual(r["state"]["SLDE"]["status"], "closed")

    def test_becomes_an_ordinary_holding_when_it_fills(self):
        r = rec.reconcile(self._pending(), rec._positions_from(_pos(SLDE=(17, 23.55))), {})
        got = r["state"]["SLDE"]
        self.assertEqual(got["status"], "partial")
        self.assertEqual(got["target_total"], 410.0)
        self.assertEqual(got["shares"], 17)
        self.assertEqual(got["source"], "agent_replacement")


if __name__ == "__main__":
    unittest.main()


class TestBrokerRounding(unittest.TestCase):
    """The broker rounds average_buy_price to the cent; the state file does not."""

    def test_sub_cent_disagreement_is_not_drift(self):
        # PAA filled at 24.7499 and reads back from the broker as 24.750000. Reporting
        # that as drift would flag a correctly synchronised file every single run.
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(5, 77.63),
                                                             PAA=(14, 24.75))))
        self.assertEqual(r["drifted"], [])

    def test_the_more_precise_local_price_is_kept(self):
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(5, 77.63),
                                                             PAA=(14, 24.75))))
        self.assertEqual(r["state"]["PAA"]["avg_price"], 24.7499)

    def test_a_real_price_change_still_wins(self):
        # A genuine re-average from a second fill is more than a rounding step away.
        r = rec.reconcile(_state(), rec._positions_from(_pos(STNG=(5, 77.63),
                                                             PAA=(20, 26.10))))
        self.assertEqual(r["state"]["PAA"]["avg_price"], 26.1)
        self.assertEqual(len(r["drifted"]), 1)


class TestReport(unittest.TestCase):
    def test_open_sells_are_surfaced_even_when_nothing_drifted(self):
        r = rec.reconcile(_state(),
                          rec._positions_from(_pos(STNG=(5, 77.63), PAA=(14, 24.75))),
                          rec._open_orders_from(TestPendingOrders.ORDERS))
        text = rec.report(r, applied=False)
        self.assertIn("IN AGREEMENT", text)
        self.assertIn("OPEN ORDERS", text)
        self.assertIn("25.99", text)


class TestOpenBuyOrders(unittest.TestCase):
    """An open order against a held position is not necessarily an exit."""

    ORDERS = {"data": {"orders": [
        {"id": "buy-leg", "symbol": "STNG", "side": "buy", "state": "confirmed",
         "quantity": "10.000000", "price": "25.640000"},
        {"id": "sell-leg", "symbol": "PAA", "side": "sell", "state": "confirmed",
         "quantity": "14.000000", "price": "25.990000"},
    ]}}

    def test_an_open_buy_is_recorded_not_ignored(self):
        # AT was held with an open GTC buy at 25.64 -- the second leg of a half-built
        # position. Reading sells only did not just miss it, it ERASED the order id
        # already in the file, because a vanished order is cleared.
        o = rec._open_orders_from(self.ORDERS)
        self.assertEqual(o["STNG"]["pending_order_id"], "buy-leg")
        self.assertEqual(o["STNG"]["pending_side"], "buy")

    def test_a_live_buy_order_survives_a_reconcile(self):
        st = _state()
        st["STNG"]["pending_order_id"] = "buy-leg"
        st["STNG"]["pending_price"] = 25.64
        r = rec.reconcile(st, rec._positions_from(_pos(STNG=(5, 77.63), PAA=(14, 24.75))),
                          rec._open_orders_from(self.ORDERS))
        self.assertEqual(r["state"]["STNG"]["pending_order_id"], "buy-leg")

    def test_a_sell_wins_when_both_sides_are_working(self):
        both = {"data": {"orders": [
            {"id": "b", "symbol": "PAA", "side": "buy", "state": "confirmed",
             "quantity": "1", "price": "20.00"},
            {"id": "s", "symbol": "PAA", "side": "sell", "state": "confirmed",
             "quantity": "14", "price": "25.99"},
        ]}}
        self.assertEqual(rec._open_orders_from(both)["PAA"]["pending_side"], "sell")

    def test_both_sides_appear_in_the_report(self):
        r = rec.reconcile(_state(),
                          rec._positions_from(_pos(STNG=(5, 77.63), PAA=(14, 24.75))),
                          rec._open_orders_from(self.ORDERS))
        text = rec.report(r, applied=False)
        self.assertIn("BUY", text)
        self.assertIn("SELL", text)
