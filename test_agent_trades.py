#!/usr/bin/env python3
"""Tests for agent_trades: round trips from fills, why each sale happened, the ledger."""

import os
import tempfile
import unittest

import agent_trades as at


def _o(oid, sym, side, qty, px, when, tif="gtc", typ="limit"):
    return {"id": oid, "symbol": sym, "side": side, "cumulative_quantity": str(qty),
            "average_price": str(px), "last_transaction_at": when + "T15:00:00Z",
            "time_in_force": tif, "type": typ, "state": "filled"}


def _ledger(*orders):
    return {o["id"]: o for o in orders}


class TestRoundTrips(unittest.TestCase):
    def test_a_buy_and_a_sell_make_one_trade(self):
        t = at.closed_trades(_ledger(_o("1", "OSPN", "buy", 20, 16.48, "2026-09-04"),
                                     _o("2", "OSPN", "sell", 20, 17.24, "2026-09-15")))
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["pnl"], 15.2)
        self.assertEqual(t[0]["days"], 11)
        self.assertEqual(t[0]["return_pct"], 4.61)

    def test_adds_and_partial_sales_belong_to_one_trade(self):
        """NUTX: bought twice, sold in two lots the same day."""
        t = at.closed_trades(_ledger(
            _o("1", "NUTX", "buy", 1, 197.21, "2026-09-04"),
            _o("2", "NUTX", "buy", 1, 188.50, "2026-09-08"),
            _o("3", "NUTX", "sell", 1, 210.05, "2026-09-14"),
            _o("4", "NUTX", "sell", 1, 215.00, "2026-09-14")))
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["shares"], 2)
        self.assertEqual(t[0]["pnl"], round(210.05 + 215.0 - 197.21 - 188.5, 2))
        self.assertEqual(t[0]["opened"], "2026-09-04")

    def test_a_name_bought_back_is_a_second_trade(self):
        """T was sold 09-04 and bought again 09-08."""
        t = at.closed_trades(_ledger(
            _o("1", "T", "buy", 10, 25.89, "2026-08-28"),
            _o("2", "T", "sell", 10, 25.715, "2026-09-04", tif="gfd"),
            _o("3", "T", "buy", 10, 25.56, "2026-09-08"),
            _o("4", "T", "sell", 10, 26.43, "2026-09-15")))
        self.assertEqual([(x["opened"], x["closed"]) for x in t],
                         [("2026-08-28", "2026-09-04"), ("2026-09-08", "2026-09-15")])

    def test_an_open_position_is_not_a_trade(self):
        self.assertEqual(at.closed_trades(_ledger(
            _o("1", "FRO", "buy", 4, 46.13, "2026-09-04"))), [])

    def test_trades_opened_before_the_value_book_are_left_out(self):
        t = at.closed_trades(_ledger(_o("1", "ANF", "buy", 3, 104.8, "2026-08-20"),
                                     _o("2", "ANF", "sell", 3, 110.95, "2026-08-24")))
        self.assertEqual(t, [])

    def test_fractional_dust_still_closes_the_trade(self):
        t = at.closed_trades(_ledger(_o("1", "X", "buy", 1.0000004, 10, "2026-09-01"),
                                     _o("2", "X", "sell", 1, 11, "2026-09-02")))
        self.assertEqual(len(t), 1)

    def test_a_sell_without_a_buy_on_record_is_ignored(self):
        self.assertEqual(at.closed_trades(_ledger(
            _o("1", "GAIN", "sell", 11, 16.47, "2026-08-24"))), [])


class TestReasons(unittest.TestCase):
    def test_gfd_from_the_agent_era_is_a_thesis_break(self):
        self.assertEqual(at.reason(_o("1", "X", "sell", 1, 1, "2026-10-08", tif="gfd")),
                         at.REASON_BREAK)

    def test_gfd_before_the_agent_was_a_hand_sale(self):
        """The 09-04 rotation out of KMT, PAA, STNG and T used day orders."""
        self.assertEqual(at.reason(_o("1", "KMT", "sell", 1, 1, "2026-09-04", tif="gfd")),
                         at.REASON_MANUAL)

    def test_a_standing_limit_sell_after_the_rule_is_a_fair_value_exit(self):
        self.assertEqual(at.reason(_o("1", "OSPN", "sell", 1, 1, "2026-09-15")),
                         at.REASON_FAIR)

    def test_a_limit_sell_before_the_rule_was_manual(self):
        self.assertEqual(at.reason(_o("1", "LPG", "sell", 1, 1, "2026-09-01")),
                         at.REASON_MANUAL)

    def test_a_sale_from_the_app_is_by_hand_even_if_gfd(self):
        """The 2026-10-06 FRO sale: GFD, after the agent started, placed by the user."""
        o = dict(_o("1", "FRO", "sell", 4, 52.5, "2026-10-06", tif="gfd"), placed_agent="user")
        self.assertEqual(at.reason(o), at.REASON_HAND)

    def test_a_market_sell_is_manual(self):
        self.assertEqual(at.reason(_o("1", "X", "sell", 1, 1, "2026-10-08", typ="market")),
                         at.REASON_MANUAL)


class TestSummaryAndLedger(unittest.TestCase):
    def test_summary(self):
        trades = [{"pnl": 10.0, "return_pct": 5.0, "days": 10, "reason": "a"},
                  {"pnl": -4.0, "return_pct": -2.0, "days": 4, "reason": "b"}]
        s = at.summary(trades)
        self.assertEqual((s["count"], s["wins"], s["win_rate_pct"], s["pnl"]),
                         (2, 1, 50.0, 6.0))
        self.assertEqual(s["by_reason"], {"a": 10.0, "b": -4.0})
        self.assertEqual(at.summary([]), {})

    def test_the_ledger_keeps_fills_past_the_fetch_window(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "fills_ledger.json")
        at.update_ledger(path, {"data": {"orders": [_o("1", "X", "buy", 1, 10,
                                                       "2026-08-24")]}})
        led = at.update_ledger(path, {"data": {"orders": [_o("2", "X", "sell", 1, 11,
                                                             "2026-10-06")]}})
        self.assertEqual(sorted(led), ["1", "2"])
        self.assertEqual(len(at.closed_trades(led)), 1)

    def test_unfilled_orders_stay_out_of_the_ledger(self):
        d = tempfile.mkdtemp()
        o = dict(_o("1", "X", "buy", 0, 10, "2026-10-06"), state="cancelled")
        self.assertEqual(at.update_ledger(os.path.join(d, "l.json"),
                                          {"data": {"orders": [o]}}), {})

    def test_a_missing_or_corrupt_ledger_starts_empty(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "l.json")
        self.assertEqual(at.load_ledger(path), {})
        with open(path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(at.load_ledger(path), {})

    def test_closed_since(self):
        trades = [{"closed": "2026-10-05"}, {"closed": "2026-10-06"}]
        self.assertEqual(at.closed_since(trades, "2026-10-05", "2026-10-06"),
                         [{"closed": "2026-10-06"}])


if __name__ == "__main__":
    unittest.main()
