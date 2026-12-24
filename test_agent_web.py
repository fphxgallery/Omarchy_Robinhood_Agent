#!/usr/bin/env python3
"""Tests for agent_web: the numbers on the page, the history it keeps, and that it escapes."""

import json
import os
import tempfile
import unittest

import agent_web as aw


def _plan(**over):
    p = {"generated_for": "2026-10-05", "snapshot": "2026-10-05", "account_value": 3271.08,
         "cash": 426.50, "items": [], "notes": [], "refusals": [],
         "positions": [
             {"ticker": "FRO", "sector": "Energy", "shares": 4, "avg_price": 46.13,
              "price": 53.75, "buy_below": 50.24, "fair": 66.99, "runway_pct": 24.6,
              "pnl_pct": 16.5, "remaining": 232.99, "in_snapshot": True},
             {"ticker": "GPOR", "sector": "Energy", "shares": 2, "avg_price": 179.20,
              "price": 157.84, "buy_below": 234.51, "fair": 312.68, "runway_pct": 98.1,
              "pnl_pct": -11.9, "remaining": 56.11, "in_snapshot": True}]}
    p.update(over)
    return p


class TestHistory(unittest.TestCase):
    def test_row_numbers(self):
        r = aw.history_row(_plan())
        self.assertEqual(r["equity"], round(4 * 53.75 + 2 * 157.84, 2))
        self.assertEqual(r["cost"], round(4 * 46.13 + 2 * 179.20, 2))
        self.assertEqual(r["unrealized"], round(r["equity"] - r["cost"], 2))
        self.assertEqual(r["fair_value"], round(4 * 66.99 + 2 * 312.68, 2))

    def test_a_same_day_rerun_replaces_rather_than_adds(self):
        """The 2026-10-05 re-run is the same trading day, not a second data point."""
        d = tempfile.mkdtemp()
        path = os.path.join(d, "history.jsonl")
        aw.record_history(path, _plan(account_value=3000))
        aw.record_history(path, _plan(account_value=3271.08))
        rows = aw.load_history(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["account_value"], 3271.08)

    def test_days_accumulate_in_order(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "history.jsonl")
        aw.record_history(path, _plan(generated_for="2026-10-06"))
        aw.record_history(path, _plan(generated_for="2026-10-05"))
        self.assertEqual([r["date"] for r in aw.load_history(path)],
                         ["2026-10-05", "2026-10-06"])

    def test_a_corrupt_line_does_not_blank_the_history(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "history.jsonl")
        with open(path, "w") as fh:
            fh.write('{"date": "2026-10-05", "account_value": 1}\nnot json\n')
        self.assertEqual(len(aw.load_history(path)), 1)


class TestRender(unittest.TestCase):
    def test_verdicts(self):
        self.assertEqual(aw.verdict(_plan()), "Nothing to do")
        self.assertEqual(aw.verdict(_plan(items=[{"action": "place_buy"}])), "One buy planned")
        self.assertEqual(aw.verdict(_plan(items=[{"action": "place_buy"}] * 3), live=True),
                         "Three buys placed")
        self.assertEqual(aw.verdict(_plan(items=[{"action": "place_buy"},
                                                 {"action": "place_sell"}])),
                         "Two orders planned")
        self.assertEqual(aw.verdict(_plan(refusals=["stale"])), "Plan refused")
        self.assertEqual(aw.verdict(_plan(), failed=True), "Last run failed")

    def test_page_has_the_numbers_and_holdings(self):
        page = aw.render(_plan(), [], [])
        self.assertIn("$3,271.08", page)
        self.assertIn("FRO", page)
        self.assertIn("GPOR", page)
        self.assertIn("DRY RUN", page)

    def test_planned_orders_are_on_the_runs_page(self):
        plan = _plan(items=[{"action": "place_buy", "ticker": "HRTG", "shares": 1,
                             "limit_price": 33.99, "rule": "top-up"}])
        page = aw.render(plan, [], [])
        self.assertIn("1 order", page)                    # the Last run tile
        self.assertIn("(planned)", page)
        self.assertNotIn("Buy 1 <b>HRTG</b>", page)
        runs = aw.runs_page([], plan=plan)
        self.assertIn("<h3>Latest run<", runs)
        self.assertIn('<b>HRTG</b><div class="otk"><span class="pill accent">Buy</span>'
                      '<span class="pill dim">not sent · dry run</span></div><div class="ofl">'
                      '</div></td><td class="nw oc">1 sh @ $33.99', runs)
        self.assertIn("not sent · dry run", runs)

    def _live(self):
        sell = {"action": "place_sell", "ticker": "FRO", "shares": 10, "limit_price": 30.0,
                "time_in_force": "gtc", "ref_id": "r-s",
                "rule": "no open exit; sell the full position at fair value 30.00"}
        buy = {"action": "place_buy", "ticker": "EVER", "shares": 25, "limit_price": 19.39,
               "time_in_force": "gtc", "ref_id": "r-b", "new_position": True,
               "sector": "Communication Services",
               "rule": "NEW POSITION in an empty slot: EVER, rank 4, Communication Services "
                       "sector (new to the book), X, 9.3% below the 21.39 buy-below; 25 sh"}
        plan = _plan(items=[sell, buy])
        plan["positions"][0].update(ticker="FRO", shares=10, price=24.0)
        return plan, sell, buy

    def test_live_orders_are_spelled_out(self):
        plan, sell, buy = self._live()
        res = {"results": [{"ref_id": "r-s", "verified": True},
                           {"ref_id": "r-b", "verified": True}], "unverified": [],
               "not_sent": []}
        card = aw.runs_page([], True, plan, run_files={"results": res})
        self.assertIn('<b>FRO</b><div class="otk"><span class="pill down">Sell</span>', card)
        self.assertIn("10 sh @ $30.00", card)
        self.assertNotIn("good till cancelled", card)        # GTC is the norm, unsaid
        self.assertIn("Fair-value exit, whole position · last $24.00, needs +25.0%", card)
        self.assertIn("New position · rank 4 · Communication Services · 9.3% under "
                      "buy-below $21.39", card)
        self.assertNotIn(">working<", card)                  # working needs no pill
        self.assertIn("$300.00", card)                       # sells if all fill
        self.assertIn("$484.75", card)                       # buys reserved
        self.assertIn("none yet", card)

    def test_fills_and_unconfirmed_orders_show(self):
        plan, sell, buy = self._live()
        res = {"results": [{"ref_id": "r-s"}], "not_sent": [],
               "unverified": [{"ticker": "EVER", "action": "place_buy", "ref": "r-b",
                               "problem": "not found"}]}
        fills = {"data": {"orders": [{"ref_id": "r-s", "average_price": "30.05"}]}}
        rows = aw.order_rows(plan, True, {"results": res, "fills_post": fills})
        self.assertEqual([r["status"] for r in rows], ["filled @ $30.05", "sent · not confirmed"])
        partly = {"data": {"orders": [{"ref_id": "r-s", "cumulative_quantity": "4.0"}]}}
        rows = aw.order_rows(plan, True, {"results": {"results": []}, "orders_post": partly})
        self.assertEqual(rows[0]["status"], "partly filled · 4 of 10")

    def test_runs_page_folds_cancels_and_splits_the_notes(self):
        plan, sell, buy = self._live()
        plan["items"].insert(0, {"action": "cancel", "ticker": "FRO", "order_id": "o1",
                                 "rule": "exit covers 8 of 10 shares held"})
        plan["positions"][0].update(estimate_cut=True, estimate_change_pct=-12.0, fair=27.0,
                                    exit_price=30.0, lower_count=2, lower_needed=3)
        plan["notes"] = ["FRO: ESTIMATE CUT -- implied forward EPS down 12.0% since "
                         "2026-10-12. No top-up while this holds; its exit stays.",
                         "FRO: fair value fell to 27.00, 10.0% below the standing exit at "
                         "30.00. Lowered only once it is 3% under on 3 snapshots in a row; "
                         "2 so far.",
                         "SLOT EMPTY: nothing passes. The slot stays cash.",
                         "AAA: an open buy order already reserves 1 sh",
                         "DDI: under a cash deal at 16.25; exit held."]
        page = aw.runs_page([], live=True, plan=plan)
        self.assertEqual(page.count("<b>FRO</b>"), 3)     # one order row, cut, watch
        self.assertIn("replaces the old order:", page)
        self.assertIn("<h3>Estimate cuts", page)
        self.assertIn('<td class="num muted">Oct 12', page)
        self.assertIn("<h3>Exits under watch", page)
        self.assertIn('title="2 of 3 snapshots"', page)
        self.assertIn('<div class="call"><b>Slot empty.</b> nothing passes.', page)
        self.assertIn('<tr class="muted"><td>AAA</td><td>buy already working</td></tr>', page)
        self.assertIn('DDI</b></td><td>under a cash deal at 16.25</td>', page)
        self.assertIn('class="card hbc"', page)
        self.assertNotIn("fair value fell to", page)

    def test_held_back_reasons_are_cut_to_one_line(self):
        r = aw._short_reason
        self.assertEqual(r("top-up waits -- reported 2026-11-11 (Nov 11/a) but trailing EPS 2.30 "
                           "is unchanged since 2026-11-10: the screen has not posted the report "
                           "yet."), "top-up waits for Finviz to post the Nov 11 report")
        self.assertEqual(r("under a cash deal at 16.25; exit held at 16.01, 1.5% under the "
                           "offer. No reprice."), "cash deal at 16.25 · exit 16.01")
        self.assertEqual(r("top-up of 1 sh deferred to the next run -- this run's 10 buys went "
                           "10 to top-ups further below their slot."),
                         "1 sh top-up waits a run · buy cap")
        self.assertLessEqual(len(r("x" * 200)), 52)                     # unknown: cut short

    def test_mode_pill_turns_red_when_the_last_run_failed(self):
        ok = [{"date": "2026-11-11", "start": "15:30:00", "start_et": "17:30",
               "outcome": "ok", "detail": "10 orders planned"}]
        bad = [dict(ok[0], outcome="failed", detail="auth failed")]
        self.assertIn('<span class="pill live" id="modepill">LIVE</span>',
                      aw._status_line(ok, "", True))
        self.assertIn('<span class="pill down" id="modepill" title="auth failed">RUN FAILED',
                      aw._status_line(bad, "", True))

    def test_every_page_has_the_same_top_bar(self):
        import web_theme
        old = web_theme.STATUS
        web_theme.STATUS = '<span class="pill live">RUNSTATUS</span>'
        try:
            pages = {"runs": aw.runs_page([], True, _plan()),
                     "trades": aw.trades_page([]),
                     "rank": aw.rank_page("2026-11-11", [])}
        finally:
            web_theme.STATUS = old
        for name, page in pages.items():
            self.assertIn('<a class="home" href="index.html" title="Dashboard">⌂</a> / <b>', page,
                          name)
            self.assertIn("RUNSTATUS", page, name)
        self.assertIn("<b>Top 100</b> <span class=\"muted\">· snapshot Nov 11</span>",
                      pages["rank"])
        self.assertIn("<b>Trades</b> <span class=\"muted\">· since Aug 24</span>",
                      pages["trades"])

    def test_notes_and_rules_are_escaped(self):
        page = aw.runs_page([], plan=_plan(notes=["X: <script>alert(1)</script>"]))
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)

    def test_shared_industries_are_flagged(self):
        book = [dict(_plan()["positions"][0], industry="Oil & Gas Midstream",
                     industry_group="Oil & Gas Midstream"),
                dict(_plan()["positions"][0], ticker="TNK", industry="Oil & Gas Midstream",
                     industry_group="Oil & Gas Midstream"),
                dict(_plan()["positions"][1], industry="Oil & Gas E&P",
                     industry_group="Oil & Gas E&P")]
        self.assertEqual(aw.shared_industries(book), [("Oil & Gas Midstream", ["FRO", "TNK"])])
        page = aw.render(_plan(positions=book), [], [])
        self.assertIn("● oil &amp; gas midstream ×2", page)       # on the sector header
        self.assertEqual(page.count('>SHARED INDUSTRY</span>'), 2)

    def test_no_flag_when_every_industry_is_distinct(self):
        self.assertNotIn("shares an industry:", aw.render(_plan(), [], []))

    def test_live_mode_is_visible(self):
        self.assertIn(">LIVE<", aw.render(_plan(), [], [], live=True))

    def test_working_buys_are_listed_with_the_holdings(self):
        """Earlier runs' buys from open_buys, today's from items once a live run sent them."""
        plan = _plan(open_buys=[{"ticker": "YALA", "shares": 75, "price": 5.44, "held": False,
                                 "sector": "Technology"},
                                {"ticker": "FRO", "shares": 1, "price": 53.0, "held": True}],
                     items=[{"action": "place_buy", "ticker": "APAM", "shares": 14,
                             "limit_price": 35.0, "rule": "new", "sector": "Financial"}])
        live = aw.render(plan, [], [], live=True)
        self.assertIn("Financial · 1 of 4", live)                 # today's buy, in its sector
        self.assertNotIn("Other ·", live)
        self.assertIn('<b>YALA</b></span><span class="badges"><span class="pill accent" '
                      'title="new buy resting until it fills">PENDING 75 @ 5.44</span>', live)
        self.assertIn('<b>APAM</b></span><span class="badges"><span class="pill accent"', live)
        self.assertIn("+1 pending @ 53.00", live)                 # FRO's add, in its tooltip
        self.assertIn("+2 pending", live)
        self.assertIn("Technology · 1 of 4", live)                # YALA lands in its sector
        dry = aw.render(plan, [], [])
        self.assertNotIn("<td>APAM</td>", dry)                     # a dry run sent nothing

    def test_sectors_are_grouped_biggest_first_with_a_footer(self):
        page = aw.render(_plan(), [], [])
        self.assertIn("Energy · 2 of 4", page)
        self.assertRegex(page, r"\d+ open slots · \$426 cash free · 10 of 11 sectors unheld")

    def test_routine_notes_fold_into_one_line(self):
        plan = _plan(notes=["GPOR: actionable, but 56.11 of room buys no whole share at 161.24.",
                            "TNK: actionable, but 18.23 of room buys no whole share at 101.24.",
                            "HRTG: an open buy order already reserves slot capital; no top-up.",
                            "X: THESIS BREAK confirmed on roe"])
        notes = aw.today_notes(plan)
        self.assertEqual(notes[0], ("urgent", "X: THESIS BREAK confirmed on roe"))
        self.assertIn(("", "GPOR, TNK: slot room under one share"), notes)
        self.assertIn(("", "HRTG: buy already working"), notes)

    def test_a_deposit_shows_on_the_account_tile(self):
        rows = [_row("2026-10-05", 3271.08, 774.83, 213.27, cash=426.5),
                _row("2026-10-06", 4968.27, 779.09, 212.37, flow=1700.0)]
        page = aw.render(_plan(generated_for="2026-10-06"), rows, [])
        self.assertIn("+$1,700 deposit today", page)

    def test_two_history_points_draw_a_chart(self):
        rows = [_row("2026-10-05", 3271.08, 774.83, 213.27),
                _row("2026-10-06", 3300.0, 779.09, 212.37)]
        page = aw.render(_plan(), rows, [])
        self.assertIn("<polyline", page)

    def test_no_external_resources(self):
        """Served on a LAN; must render with the internet down. Inline script only."""
        page = aw.render(_plan(), [], [])
        self.assertNotIn("http://", page.replace("http-equiv", ""))
        self.assertNotIn("https://", page)
        self.assertNotIn("<script src", page)
        self.assertNotIn("<link", page)

    def test_theme_toggle_and_nav(self):
        page = aw.render(_plan(), [], [])
        self.assertIn('id="theme"', page)
        for href in ("index.html", "analyst/latest.html", "trades.html", "runs.html"):
            self.assertIn('href="%s"' % href, page)
        self.assertIn('class="tape"', page)
        self.assertIn('<div aria-hidden="true">', page)          # the loop's second copy
        self.assertIn('data-k="pl"', page)                 # sortable within sectors


def _quotes(spy=774.83, iwn=213.27):
    return {"data": {"results": [
        {"quote": {"symbol": "SPY", "previous_close": "1"},
         "close": {"symbol": "SPY", "price": str(spy)}},
        {"quote": {"symbol": "IWN", "previous_close": "1"},
         "close": {"symbol": "IWN", "price": str(iwn)}}]}}


def _row(date, value, spy, iwn, flow=0.0, **kw):
    return dict({"date": date, "account_value": value, "bench": {"SPY": spy, "IWN": iwn},
                 "flow": flow}, **kw)


class TestAccountCard(unittest.TestCase):
    def test_no_where_the_money_is_label_and_bigger_lines(self):
        html = aw.account_card({"account_value": 1000.0, "cash": 200.0}, [],
                               [{"ticker": "A", "sector": "Energy", "shares": 1, "price": 800}],
                               0.0)
        self.assertIn('class="card acct"', html)
        self.assertNotIn("Where the money is", html)
        self.assertIn('class="hl muted">return starts', html)
        self.assertIn('class="alloc"', html)


class TestCashPill(unittest.TestCase):
    def test_one_pill_deposit_first_then_income(self):
        dep = aw._cash_pill({"flow": 2500.0}, 151.5, "2026-11-09")
        self.assertIn('class="pill up"', dep)
        self.assertIn(">+$2,500 deposit today<", dep)
        self.assertIn("income $151.50 since Nov 9", dep)          # in the tooltip
        self.assertEqual(dep.count('class="pill'), 1)
        inc = aw._cash_pill({}, 151.5, "2026-11-09")
        self.assertIn('class="pill dim"', inc)
        self.assertIn(">+$151.50 income<", inc)
        self.assertIn("withdrawn today", aw._cash_pill({"flow": -300.0}, 0.0, None))
        self.assertEqual(aw._cash_pill({}, 0.0, None), "")


class TestBenchmarks(unittest.TestCase):
    def test_closes_prefer_the_official_close(self):
        self.assertEqual(aw.bench_closes(_quotes()), {"SPY": 774.83, "IWN": 213.27})

    def test_a_stale_official_close_falls_back_to_todays_last_trade(self):
        """The 2026-10-06 run: close still dated 10-05, last trade printed 10-06 at 15:59."""
        q = {"data": {"results": [{
            "close": {"symbol": "SPY", "date": "2026-10-05", "price": "774.83"},
            "quote": {"symbol": "SPY", "last_trade_price": "779.14",
                      "venue_last_trade_time": "2026-10-06T19:59:59Z"}}]}}
        self.assertEqual(aw.bench_closes(q, "2026-10-06"), {"SPY": 779.14})
        self.assertEqual(aw.bench_closes(q, "2026-10-05"), {"SPY": 774.83})

    def test_a_mislabelled_close_block_cannot_overwrite_another_benchmark(self):
        """The 2026-12-07 run: IWN's close block said "SPY"; IWN's 205.10 replaced SPY."""
        q = {"data": {"results": [
            {"symbol": "SPY",
             "close": {"symbol": "SPY", "date": "2026-12-04", "price": "728.08"},
             "quote": {"symbol": "SPY", "last_trade_price": "721.10",
                       "venue_last_trade_time": "2026-12-07T20:59:59Z"}},
            {"symbol": "IWN",
             "close": {"symbol": "SPY", "date": "2026-12-04", "price": "207.74"},
             "quote": {"symbol": "IWN", "last_trade_price": "205.10",
                       "venue_last_trade_time": "2026-12-07T20:59:59Z"}}]}}
        self.assertEqual(aw.bench_closes(q, "2026-12-07"), {"SPY": 721.10, "IWN": 205.10})
        # Even a close dated today is not trusted under the wrong label.
        q["data"]["results"][1]["close"]["date"] = "2026-12-07"
        self.assertEqual(aw.bench_closes(q, "2026-12-07"), {"SPY": 721.10, "IWN": 205.10})

    def test_nothing_from_today_records_nothing(self):
        q = {"data": {"results": [{
            "close": {"symbol": "SPY", "date": "2026-10-05", "price": "774.83"},
            "quote": {"symbol": "SPY", "last_trade_price": "774.9",
                      "venue_last_trade_time": "2026-10-05T19:59:59Z"}}]}}
        self.assertEqual(aw.bench_closes(q, "2026-10-07"), {})

    def test_unusable_quotes_give_nothing(self):
        self.assertEqual(aw.bench_closes(None), {})
        self.assertEqual(aw.bench_closes({"data": {"results": [
            {"close": {"symbol": "AAPL", "price": "1"}}]}}), {})

    def test_returns_are_indexed_from_the_first_common_day(self):
        p = aw.performance([_row("2026-09-15", 3339.12, 757.39, 217.68),
                            _row("2026-10-05", 3271.08, 774.83, 213.27)])
        self.assertEqual(p["pct"], {"Book": -2.04, "SPY": 2.3, "IWN": -2.03})
        self.assertEqual(p["start"], "2026-09-15")

    def test_a_deposit_is_not_a_gain(self):
        """$1,000 in on day two, market flat: the book's return is 0, not +30%."""
        p = aw.performance([_row("2026-10-05", 3300.0, 700.0, 200.0),
                            _row("2026-10-06", 4300.0, 700.0, 200.0, flow=1000.0)])
        self.assertEqual(p["pct"]["Book"], 0.0)

    def test_rows_without_benchmarks_are_left_out(self):
        rows = [{"date": "2026-10-01", "account_value": 1.0},
                _row("2026-10-05", 100.0, 700.0, 200.0)]
        self.assertEqual(aw.performance(rows), {})

    def test_cash_explained_by_fills_is_not_a_flow(self):
        prev = {"date": "2026-10-05", "cash": 426.50}
        plan = {"generated_for": "2026-10-06", "cash": 426.50 - 33.99}
        fills = {"data": {"orders": [{"side": "buy", "cumulative_quantity": "1",
                                      "average_price": "33.99",
                                      "last_transaction_at": "2026-10-06T14:00:00Z"}]}}
        self.assertEqual(aw.detect_flow(prev, plan, fills), 0.0)

    def test_unexplained_cash_is_a_flow_and_small_residue_is_a_dividend(self):
        prev = {"date": "2026-10-05", "cash": 426.50}
        self.assertEqual(aw.detect_flow(prev, {"generated_for": "2026-10-06",
                                               "cash": 926.50}, None), 500.0)
        self.assertEqual(aw.detect_flow(prev, {"generated_for": "2026-10-06",
                                               "cash": 430.10}, None), 0.0)

    def test_a_special_dividend_is_income_not_a_deposit(self):
        """2026-11-09: VISN paid $151.50 and the report said '$152 deposited today'."""
        prev = {"date": "2026-11-06", "cash": 4353.30}
        plan = {"generated_for": "2026-11-09", "cash": 3702.99}
        fills = {"data": {"orders": [{"side": "buy", "cumulative_quantity": "1",
                                      "average_price": "801.81",
                                      "last_transaction_at": "2026-11-09T14:30:00Z"}]}}
        self.assertEqual(aw.detect_flow(prev, plan, fills), 0.0)
        self.assertEqual(aw.detect_income(prev, plan, fills), 151.5)
        self.assertEqual(aw.cash_note({"flow": 0.0, "income": 151.5}),
                         "+$152 dividends or other income today")
        self.assertEqual(aw.cash_note({"flow": 2200.0, "income": 0.0}), "$2,200 deposited today")
        self.assertEqual(aw.cash_note({"flow": 0.0, "income": 0.0}), "")

    def test_cents_are_neither(self):
        prev = {"date": "2026-11-05", "cash": 4883.51}
        plan = {"generated_for": "2026-11-06", "cash": 4883.69}
        self.assertEqual((aw.detect_flow(prev, plan, None), aw.detect_income(prev, plan, None)),
                         (0.0, 0.0))

    def test_fills_outside_the_window_are_ignored(self):
        prev = {"date": "2026-10-05", "cash": 426.50}
        plan = {"generated_for": "2026-10-06", "cash": 426.50}
        fills = {"data": {"orders": [{"side": "sell", "cumulative_quantity": "10",
                                      "average_price": "50",
                                      "last_transaction_at": "2026-10-05T14:00:00Z"}]}}
        self.assertEqual(aw.detect_flow(prev, plan, fills), 0.0)

    def test_record_history_stores_closes_and_flow(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "history.jsonl")
        aw.record_history(path, _plan(generated_for="2026-10-05", cash=426.50),
                          aw.bench_closes(_quotes()))
        rows = aw.record_history(path, _plan(generated_for="2026-10-06", cash=926.50),
                                 {"SPY": 780.0, "IWN": 214.0})
        self.assertEqual(rows[0]["bench"], {"SPY": 774.83, "IWN": 213.27})
        self.assertEqual(rows[1]["flow"], 500.0)
        self.assertEqual(rows[1]["income"], 0.0)

    def test_a_rerender_without_inputs_keeps_the_runs_closes_and_flow(self):
        # 2026-10-12: a failed run re-rendered Friday's plan with no benchmark or fills.
        d = tempfile.mkdtemp()
        path = os.path.join(d, "history.jsonl")
        aw.record_history(path, _plan(generated_for="2026-10-08", cash=5189.70), {"SPY": 1.0})
        fills = {"data": {"orders": [{"side": "buy", "cumulative_quantity": "1",
                                      "average_price": "951.34",
                                      "last_transaction_at": "2026-10-09T13:35:00Z"}]}}
        aw.record_history(path, _plan(generated_for="2026-10-09", cash=4238.36),
                          {"SPY": 778.53, "IWN": 210.87}, fills)
        rows = aw.record_history(path, _plan(generated_for="2026-10-09", cash=4238.36))
        self.assertEqual(rows[1]["bench"], {"SPY": 778.53, "IWN": 210.87})
        self.assertEqual(rows[1]["flow"], 0.0)

    def test_a_failed_run_records_no_history(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "plan.json")
        with open(p, "w") as fh:
            json.dump(_plan(), fh)
        aw.main(["--runs-dir", d, "--plan", p, "--failed"])
        self.assertFalse(os.path.exists(os.path.join(d, "history.jsonl")))

    def test_page_shows_the_comparison(self):
        rows = [_row("2026-09-15", 3339.12, 757.39, 217.68, reconstructed=True),
                _row("2026-10-05", 3271.08, 774.83, 213.27)]
        page = aw.render(_plan(), rows, [])
        self.assertIn(">Performance<", page)
        self.assertNotIn("Value vs market", page)
        self.assertIn('id="lg-book" class="neg">−2.0%</b>', page)   # legend: return over ALL
        self.assertIn('id="lg-spy" class="pos">+2.3%</b>', page)
        self.assertIn('<button data-vs="iwn" class="on">vs IWN</button>', page)
        self.assertIn('<div class="muted small">SPY +2.3% · IWN −2.0%</div>', page)
        data = json.loads(page.split('id="chart-data">')[1].split("</script>")[0])
        self.assertEqual(data["dates"], ["2026-09-15", "2026-10-05"])
        self.assertEqual(data["rebuilt"], [True, False])

    def test_page_explains_an_empty_comparison(self):
        self.assertIn("chart starts once two runs", aw.render(_plan(), [], []))


class TestInsiderTags(unittest.TestCase):
    def test_tags_from_ledger_and_six_month_change(self):
        import agent_insider as ai
        d = tempfile.mkdtemp()
        ai.update_ledger(os.path.join(d, ai.LEDGER), [
            {"ticker": "FRO", "insider": "X", "role": "CEO", "date": "2026-10-01",
             "kind": "Buy", "price": 50.0, "shares": 100.0, "value": 5000.0,
             "owned_after": 1.0, "filed": "2026-10-02"}])
        book = [dict(_plan()["positions"][0]),
                dict(_plan()["positions"][1], insider_trans_pct=-25.0)]
        tags = aw.insider_tags(_plan(positions=book), d)
        self.assertEqual(tags, {"FRO": "insider buy", "GPOR": "insiders selling"})
        page = aw.render(_plan(positions=book), [], [], tags=tags)
        self.assertIn('<span class="pill up" title="insider buy (report-only)">INSIDER BUY</span>',
                      page)
        self.assertIn('<span class="pill down" title="insiders selling (report-only)">'
                      'INSIDER SELL</span>', page)

    def test_no_ledger_no_tags(self):
        self.assertEqual(aw.insider_tags(_plan(), "/nonexistent"), {})


class TestNews(unittest.TestCase):
    def test_flags_and_headline_under_a_holding(self):
        news = {"FRO": {"flags": ["offering"], "today": [], "latest": None,
                        "flagged": [{"when": "2026-10-05T07:00", "flags": ["offering"],
                                     "headline": "Frontline prices offering",
                                     "source": "PR Newswire"}]}}
        page = aw.render(_plan(), [], [], news=news)
        self.assertIn('>NEWS: OFFERING</span>', page)
        self.assertIn("Oct 5: Frontline prices offering", page)        # in the tooltip

    def test_no_news_no_row(self):
        self.assertNotIn('class="news"', aw.render(_plan(), [], []))


class TestAnalystCard(unittest.TestCase):
    NOTE = {"headline": "Cash is <the> exposure", "kind": "weekly", "model": "m",
            "date": "2026-10-09",
            "observations": [{"kind": "risk", "text": "55% cash"}],
            "watch": [{"ticker": "UHS", "why": "stale date"}],
            "questions": ["Why three runs?"],
            "rule_suggestions": [{"rule": "Top-ups", "change": "gate them", "evidence": "HRTG",
                                  "test": "replay", "confidence": "low"}]}

    def test_card_renders_escaped_with_suggestions_folded(self):
        page = aw.render(_plan(), [], [], analyst=self.NOTE)
        self.assertIn("Analyst · weekly review", page)
        self.assertIn("Cash is &lt;the&gt; exposure", page)
        self.assertNotIn("<details>", page.split('card analyst"')[1].split("</div>")[0])
        self.assertNotIn("55% cash", page)                           # observations live on
        self.assertNotIn("Full note", page)                          # the sidebar links it
        self.assertNotIn("Evidence: HRTG", page)                     # that is on its own page

    def test_no_note_no_card(self):
        self.assertNotIn('class="analyst"', aw.render(_plan(), [], []))


class TestChart(unittest.TestCase):
    def test_impact_is_the_biggest_dollar_move(self):
        plan = _plan(positions=[
            dict(ticker="A", shares=10, price=110.0, change_pct=10.0),     # +$100
            dict(ticker="B", shares=100, price=9.0, change_pct=-10.0),     # -$100.00 exact tie
            dict(ticker="C", shares=1, price=500.0, change_pct=-50.0)])    # -$500
        self.assertEqual(aw.impact(plan), {"ticker": "C", "dollars": -500.0, "pct": -50.0})
        self.assertEqual(aw.impact(_plan(positions=[dict(ticker="A", shares=1, price=1.0)])),
                         {})

    def test_chart_data_carries_the_tooltips(self):
        rows = [_row("2026-10-05", 3271.08, 774.83, 213.27),
                _row("2026-10-06", 4968.27, 779.09, 212.37, flow=1700.0,
                     impact={"ticker": "GPOR", "dollars": 6.8, "pct": 2.15})]
        d = aw.chart_data(rows)
        self.assertEqual(d["flow"], ["", "Deposit +$1,700.00"])
        self.assertEqual(d["impact"][1], "GPOR +$6.80 (+2.1%)")
        self.assertEqual(d["change"][1], "−$2.81 (−0.09%)")       # the deposit taken out
        self.assertEqual(d["spy"], [774.83, 779.09])


class TestTradesSection(unittest.TestCase):
    T = [{"ticker": "OSPN", "opened": "2026-09-04", "closed": "2026-09-15", "days": 11,
          "shares": 20, "pnl": 15.2, "return_pct": 4.61, "reason": "fair-value exit",
          "entry": 16.48, "exit": 17.24},
         {"ticker": "NVO", "opened": "2026-09-04", "closed": "2026-09-15", "days": 11,
          "shares": 8, "pnl": -22.26, "return_pct": -6.11, "reason": "fair-value exit",
          "entry": 45.52, "exit": 42.74},
         {"ticker": "LPG", "opened": "2026-08-26", "closed": "2026-09-01", "days": 6,
          "shares": 8, "pnl": 15.74, "return_pct": 4.02, "reason": "manual",
          "entry": 48.89, "exit": 50.86}]

    def test_main_page_shows_only_the_realized_tile(self):
        page = aw.render(_plan(), [], [], trades=self.T)
        self.assertNotIn("<h3>Closed trades", page)
        self.assertIn("+$8.68", page)                  # 15.20 - 22.26 + 15.74
        self.assertIn("3 trades · 2 won", page)

    def test_trades_page_has_the_log(self):
        page = aw.trades_page(self.T)
        self.assertLess(page.index("<b>NVO</b>"), page.index("<b>LPG</b>"))
        self.assertIn("−$22.26", page)
        self.assertIn("2 of 3", page)
        self.assertIn("By reason", page)
        self.assertIn("Realized P&amp;L over time", page)
        self.assertIn('<span class="pill up" title="fair-value exit">fair-value exit</span>', page)
        self.assertRegex(page, r"Sep 4(, 2026)? → Sep 15(, 2026)? · 11d")
        self.assertIn("$45.52 → $42.74", page)
        self.assertIn("LPG / NVO", page)                # best / worst
        self.assertIn("1.4×", page)                      # 30.94 won / 22.26 lost

    def test_empty(self):
        self.assertIn("No closed trades yet", aw.trades_page([]))

    def test_main_builds_the_ledger_from_fills(self):
        d = tempfile.mkdtemp()
        p, f = os.path.join(d, "plan.json"), os.path.join(d, "fills.json")
        with open(p, "w") as fh:
            json.dump(_plan(), fh)
        with open(f, "w") as fh:
            json.dump({"data": {"orders": [
                {"id": "1", "symbol": "X", "side": "buy", "cumulative_quantity": "1",
                 "average_price": "10", "last_transaction_at": "2026-09-01T15:00:00Z",
                 "state": "filled"},
                {"id": "2", "symbol": "X", "side": "sell", "cumulative_quantity": "1",
                 "average_price": "12", "last_transaction_at": "2026-09-20T15:00:00Z",
                 "state": "filled", "type": "limit", "time_in_force": "gtc"}]}}, fh)
        aw.main(["--runs-dir", d, "--plan", p, "--fills", f])
        self.assertTrue(os.path.exists(os.path.join(d, "fills_ledger.json")))
        with open(os.path.join(d, "web", "index.html")) as fh:
            self.assertIn("+$2.00", fh.read())


class TestRuns(unittest.TestCase):
    def test_parses_ok_failed_and_planned(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "2026-10-05"))
        with open(os.path.join(d, "2026-10-05", "run.log"), "w") as fh:
            fh.write("13:46:38  --- value book 2026-10-05 ---\n"
                     "13:48:19    plan 2026-10-05  snapshot x  0 item(s)\n"
                     "13:48:20  done in 1m 42s\n"
                     "13:54:49  --- value book 2026-10-05 ---\n"
                     "13:58:38  capture failed with rc=1 after 3m 49s; stopping.\n"
                     "13:59:02  --- value book 2026-10-05 ---\n"
                     "14:04:25    plan 2026-10-05  snapshot x  1 item(s)  DRY RUN\n"
                     "14:04:26  done in 5m 25s\n")
        runs = aw.recent_runs(d)
        self.assertEqual([r["outcome"] for r in runs], ["ok", "failed", "ok"])
        self.assertIn("1 order planned", runs[0]["detail"])
        self.assertIn("capture failed", runs[1]["detail"])
        self.assertIn("nothing to do", runs[2]["detail"])

    def test_holiday_run_is_finished_not_running(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "2026-11-26"))
        with open(os.path.join(d, "2026-11-26", "run.log"), "w") as fh:
            fh.write("15:30:28  --- value book 2026-11-26 ---\n"
                     "15:30:28    run dir /x/2026-11-26\n"
                     "15:30:28  2026-11-26 is not a market day: nothing to do.\n")
        r = aw.recent_runs(d)[0]
        self.assertEqual((r["outcome"], r["detail"]), ("ok", "market closed · nothing to do"))


class TestEasternTime(unittest.TestCase):
    def test_phoenix_run_times_are_shown_in_eastern(self):
        from zoneinfo import ZoneInfo
        az = ZoneInfo("America/Phoenix")
        self.assertEqual(aw.to_et("2026-10-05", "13:46:38", az), "16:46")   # EDT: +3h
        self.assertEqual(aw.to_et("2026-12-07", "13:46:38", az), "15:46")   # EST: +2h


class TestNeverFailsTheRun(unittest.TestCase):
    def test_main_returns_zero_on_garbage(self):
        d = tempfile.mkdtemp()
        bad = os.path.join(d, "plan.json")
        with open(bad, "w") as fh:
            fh.write("{not json")
        self.assertEqual(aw.main(["--runs-dir", d, "--plan", bad]), 0)

    def test_main_writes_the_page(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "plan.json")
        with open(p, "w") as fh:
            json.dump(_plan(), fh)
        aw.main(["--runs-dir", d, "--plan", p])
        self.assertTrue(os.path.exists(os.path.join(d, "web", "index.html")))
        self.assertEqual(len(aw.load_history(os.path.join(d, "history.jsonl"))), 1)


class TestRankPage(unittest.TestCase):
    C = [{"rank": 1, "ticker": "KSPI", "sector": "Technology", "industry_group": "Software",
          "price": 91.87, "buy_below": 103.02, "state": "held", "status": "held or being bought",
          "blocked_by": [], "prior_rank": 1},
         {"rank": 2, "ticker": "PARR", "sector": "Energy", "industry_group": "Oil & gas",
          "price": 86.12, "buy_below": 127.55, "state": "blocked", "status": "industry held",
          "blocked_by": ["TNK"], "prior_rank": 5},
         {"rank": 3, "ticker": "INSW", "sector": "Energy", "industry_group": "Oil & gas",
          "price": 116.94, "buy_below": 97.54, "state": "price",
          "status": "price above buy-below", "blocked_by": [], "prior_rank": None}]

    def test_rows_say_why(self):
        page = aw.rank_page("2026-10-07", self.C)
        self.assertIn("industry held · TNK", page)
        self.assertIn('<span class="mv pos">↑3</span>', page)
        self.assertIn('<span class="mv muted">new</span>', page)
        self.assertIn("10.8% under", page)
        self.assertIn("needs −16.6%", page)
        self.assertIn('data-f="blocked"', page)
        self.assertIn('href="rank.html"', page)

    def test_grid_short_lists_and_linked_filters(self):
        page = aw.rank_page("2026-10-07", [dict(c) for c in self.C])
        self.assertEqual(page.count('class="pt '), 3)
        self.assertIn('data-f="blocked">Blocked<span class="cnt">1</span>', page)
        self.assertIn("Closest to buy-below", page)
        self.assertIn("Cheap enough, but blocked", page)
        self.assertIn("industry: TNK", page)
        self.assertIn('<th class="r hide-sm">Status</th>', page)
        self.assertEqual(page.count('class="list rs fl"'), 2)
        self.assertNotIn("Rank vs price", page)

    def test_one_short_list_takes_the_full_width(self):
        page = aw.rank_page("2026-10-07", [dict(c) for c in self.C[:2]])
        self.assertNotIn("Closest to buy-below", page)
        self.assertIn('class="rtwo" style="grid-template-columns:1fr"', page)

    def test_near_buy_below_tile_is_outlined(self):
        c = dict(self.C[2], price=100.0, buy_below=97.0)
        page = aw.rank_page("2026-10-07", [c])
        self.assertIn('class="pt price near"', page)
        self.assertIn("1 within 5% of buy-below", page)


class TestBackground(unittest.TestCase):
    def test_every_page_has_the_background_once_and_it_respects_the_reader(self):
        import web_theme
        page = web_theme.page("T", "lab", "<p>x</p>")
        self.assertEqual(page.count('<canvas id="silk" aria-hidden="true">'), 1)
        self.assertIn("g.uniform1f(U.k,0.28)", page)
        self.assertNotIn("SILK_K", page)
        self.assertIn("prefers-reduced-motion:reduce", web_theme.SILK)
        self.assertIn("document.hidden", web_theme.SILK)
        self.assertNotIn("http", web_theme.SILK)       # nothing is fetched from outside


class TestDashboardGlance(unittest.TestCase):
    """2026-12-24: the day's change, the movers, the short run tile and readable dates."""
    BOOK = [{"ticker": "UP", "shares": 10, "price": 11.0, "change_pct": 10.0},
            {"ticker": "DN", "shares": 10, "price": 18.0, "change_pct": -10.0},
            {"ticker": "NA", "shares": 10, "price": 18.0, "change_pct": None}]

    def test_period_changes_take_out_deposits(self):
        plan = {"generated_for": "2026-12-23", "account_value": 1110.0}
        hist = [{"date": "2026-12-21", "account_value": 800.0, "bench": {"SPY": 100, "IWN": 50}},
                {"date": "2026-12-22", "account_value": 1000.0, "bench": {"SPY": 110, "IWN": 50}},
                {"date": "2026-12-23", "account_value": 1110.0, "flow": 100.0,
                 "bench": {"SPY": 121, "IWN": 49}}]
        day, week, month = aw.period_changes(plan, hist)
        self.assertEqual((day["dollars"], round(day["pct"], 4), day["since"]),
                         (10.0, 1.0, "2026-12-22"))
        self.assertEqual({k: round(v, 4) for k, v in day["bench"].items()},
                         {"SPY": 10.0, "IWN": -2.0})
        self.assertEqual((week["dollars"], round(week["pct"], 4), week["since"]),
                         (210.0, 26.25, "2026-12-21"))     # 1.25 x 1.01
        self.assertEqual(aw.period_changes(plan, hist[2:]), [])
        self.assertIn("return starts after two runs", aw.account_card(plan, hist[2:], [], 0.0))

    def test_periods_match_the_chart(self):
        hist = [{"date": "2026-%02d-%02d" % (10 + i // 28, 1 + i % 28), "flow": 50.0 * (i == 20),
                 "account_value": 1000.0 + 7 * i + 50 * (i >= 20),
                 "bench": {"SPY": 100.0 + i, "IWN": 90.0 - i}} for i in range(40)]
        plan = {"generated_for": hist[-1]["date"], "account_value": hist[-1]["account_value"]}
        book = aw.performance(hist)["series"]["Book"]
        for c, keep in zip(aw.period_changes(plan, hist), (2, 6, 22)):   # the chart's windows
            self.assertAlmostEqual(c["pct"], (book[-1] / book[-keep] - 1) * 100)
            self.assertEqual(c["since"], hist[-keep]["date"])

    def test_account_card_shows_one_change_and_no_since_date(self):
        plan = {"generated_for": "2026-12-23", "account_value": 1110.0}
        card = aw.account_card(plan, [{"date": "2026-12-22", "account_value": 1000.0}], [], 0.0)
        self.assertEqual(card.count('<div class="chg"'), 3)
        self.assertEqual(card.count(" hidden>"), 2)
        self.assertNotIn("since", card)
        self.assertNotIn("Dec 2", card)

    def test_movers_best_to_worst(self):
        self.assertEqual([(m["ticker"], m["dollars"]) for m in aw.moves(self.BOOK)],
                         [("UP", 10.0), ("DN", -20.0)])
        card = aw.movers_card({"generated_for": "2026-12-23", "positions": self.BOOK})
        self.assertLess(card.index("<b>UP</b>"), card.index("<b>DN</b>"))
        self.assertIn("Wed Dec 23 · 1 up · 1 down", card)
        self.assertEqual(aw.movers_card({"positions": []}), "")
        self.assertEqual(aw.impact({"positions": self.BOOK})["ticker"], "DN")

    def test_run_tile_is_short_and_says_what_the_orders_were(self):
        items = [{"action": "cancel", "ticker": "SFD"}, {"action": "place_sell", "ticker": "SFD"}]
        self.assertEqual(aw.run_count({"items": items}), "2 orders")
        self.assertEqual(aw.run_mix(items, True), "1 cancel · 1 sell")
        self.assertEqual(aw.run_mix([{"action": "place_buy", "ticker": "A"}]), "buy A (planned)")
        self.assertEqual(aw.run_mix([{"action": "place_buy", "ticker": "A"}] * 4, True), "4 buys")
        self.assertEqual((aw.run_count({}), aw.run_mix([])), ("No orders", "nothing to do"))
        self.assertEqual(aw.run_count({"refusals": ["x"]}), "Refused")
        self.assertEqual(aw.run_count({}, failed=True), "Failed")

    def test_dates_read_as_words_only_where_people_see_them(self):
        import datetime
        import web_theme
        h = lambda s: web_theme.human_dates(s, datetime.date(2026, 12, 24))
        self.assertEqual(h("<b>2026-12-03</b> to 2027-01-15"), "<b>Dec 3</b> to Jan 15, 2027")
        self.assertEqual(h("2026-08-14..10-28 and 2026-08-14..2026-12-23."),
                         "Aug 14 to Oct 28 and Aug 14 to Dec 23.")
        self.assertEqual(h('<i title="2026-12-03 x">2026-12-24 07:43 ET</i>'),
                         '<i title="Dec 3 x">Dec 24 07:43 ET</i>')
        for same in ('<a href="2026-12-03.html">x</a>', '<input value="2026-12-03">',
                     '<script>var d="2026-12-03"</script>', "~/runs/2026-12-03/run.log",
                     "id-2026-12-03", "2026-13-40"):
            self.assertEqual(h(same), same)


if __name__ == "__main__":
    unittest.main()
