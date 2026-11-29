#!/usr/bin/env python3
"""Tests for the per-stock pages and the dashboard's watch badges and coming-up list."""

import json
import os
import tempfile
import unittest

import agent_stock_page as sp
import agent_web as aw


def _w(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(obj, fh)


def _pos(t="ABC", **kw):
    b = {"ticker": t, "shares": 10.0, "avg_price": 9.0, "price": 10.0, "fair": 14.0,
         "buy_below": 10.5, "pnl_pct": 11.1, "sector": "Energy", "industry": "Oil"}
    b.update(kw)
    return b


class _Runs(unittest.TestCase):
    """Two run days of files for one holding, ABC."""

    def setUp(self):
        self.runs = tempfile.mkdtemp()
        for day, price in (("2026-11-09", 10.0), ("2026-11-10", 9.5)):
            d = os.path.join(self.runs, day)
            _w(os.path.join(d, "plan_%s.json" % day), {
                "generated_for": day,
                "positions": [_pos(price=price)],
                "items": [{"action": "place_buy", "ticker": "ABC", "shares": 2,
                           "limit_price": price, "rule": "top-up"}],
                "notes": ["ABC: THESIS BREAK seen today -- roe.",
                          "ABC: actionable, but 4.01 of room buys no whole share at 9.50."],
                "open_buys": []})
            _w(os.path.join(d, "orders_%s.json" % day), {"data": {"orders": [
                {"id": "x", "symbol": "ABC", "side": "sell", "quantity": "10", "price": "14.00",
                 "state": "confirmed"}]}})
            _w(os.path.join(d, "briefing_%s.json" % day), {"holdings": [
                {"ticker": "ABC", "screen_status": "rank #12", "broken_gates_today": ["roe"],
                 "snapshot": {"pe": 7.0, "forward_pe": 6.5, "roe_pct": 9.0, "debt_eq": 0.2,
                              "profit_margin_pct": 12.0, "country": "USA",
                              "earnings_date": "Nov 20/a"}}]})
            _w(os.path.join(d, "analyst_%s.json" % day),
               {"watch": [{"ticker": "ABC", "why": "watch the ROE"}]})
        _w(os.path.join(self.runs, "fills_ledger.json"), {"o1": {
            "symbol": "ABC", "side": "buy", "cumulative_quantity": "2", "average_price": "9.50",
            "last_transaction_at": "2026-11-10T14:00:00Z", "placed_agent": "agentic"},
            "o2": {"symbol": "OLD", "side": "sell", "cumulative_quantity": "5",
                   "average_price": "20", "last_transaction_at": "2026-01-01T14:00:00Z"}})
        self.data = sp.collect(self.runs)


class TestCollect(_Runs):

    def test_series_takes_the_exit_from_the_orders(self):
        s = self.data["ABC"]["series"]
        self.assertEqual([x["price"] for x in s], [10.0, 9.5])
        self.assertEqual(s[-1]["exit_price"], 14.0)

    def test_routine_notes_are_left_out(self):
        notes = [t for _, k, t in self.data["ABC"]["events"] if k == "note"]
        self.assertEqual(len(notes), 2)
        self.assertTrue(all(n.startswith("THESIS BREAK") for n in notes))

    def test_figures_fills_and_analyst(self):
        r = self.data["ABC"]
        self.assertEqual(r["figures"][-1]["broken"], ["roe"])
        self.assertEqual(r["info"]["country"], "USA")
        kinds = {k for _, k, _ in r["events"]}
        self.assertEqual(kinds, {"order", "note", "analyst", "fill"})

    def test_pages_for_held_and_recently_traded(self):
        plan = {"positions": [_pos()], "open_buys": []}
        self.assertEqual(sp.pages_for(self.data, plan, "2026-11-10"), ["ABC"])
        self.assertNotIn("OLD", sp.pages_for(self.data, {"positions": []}, "2026-11-10"))

    def test_render_and_write(self):
        plan = {"generated_for": "2026-11-10", "positions": [_pos(thesis_watch=["roe"])],
                "open_buys": []}
        html = sp.render("ABC", self.data["ABC"], plan)
        for bit in ("THESIS 1/2", "<svg", "Gates", "Bought 2 @ 9.50", "watch the ROE",
                    "No headlines"):
            self.assertIn(bit, html)
        web = tempfile.mkdtemp()
        self.assertEqual(sp.write_pages(self.runs, web, plan), 1)
        self.assertTrue(os.path.exists(os.path.join(web, "stock", "ABC.html")))


class TestOverflow(_Runs):
    def test_short_tables_link_to_full_pages(self):
        from unittest import mock
        plan = {"generated_for": "2026-11-10", "positions": [_pos()], "open_buys": []}
        with mock.patch.object(sp, "GATE_ROWS", 1), mock.patch.object(sp, "TIMELINE_ROWS", 3):
            html = sp.render("ABC", self.data["ABC"], plan)
            self.assertIn('href="ABC-figures.html">All 2 days', html)
            self.assertIn('href="ABC-timeline.html">All 7 entries', html)
            web = tempfile.mkdtemp()
            sp.write_pages(self.runs, web, plan)
        full = open(os.path.join(web, "stock", "ABC-timeline.html")).read()
        self.assertEqual(full.count('<span class="pill'), 7)
        self.assertIn("2026-11-09", full)                     # full dates on the long page
        self.assertTrue(os.path.exists(os.path.join(web, "stock", "ABC-figures.html")))

    def test_no_overflow_page_when_it_fits(self):
        plan = {"generated_for": "2026-11-10", "positions": [_pos()], "open_buys": []}
        web = tempfile.mkdtemp()
        sp.write_pages(self.runs, web, plan)
        self.assertEqual(sorted(os.listdir(os.path.join(web, "stock"))), ["ABC.html"])
        self.assertNotIn("All ", sp.render("ABC", self.data["ABC"], plan))


class TestHeroCompany(unittest.TestCase):
    def test_company_sits_beside_the_ticker(self):
        r = {"info": {"company": "Northrim Bancorp Inc", "sector": "Financial",
                      "industry": "Banks - Regional", "country": "USA"}, "series": []}
        html = sp.hero("NRIM", r, {}, None)
        self.assertIn('NRIM<span class="hcol"><span class="hco">Northrim Bancorp Inc</span></span>', html)
        self.assertIn('class="co">Financial · Banks - Regional · USA<', html)

    def test_missing_company_comes_from_the_newest_snapshot(self):
        import gzip
        d = tempfile.mkdtemp()
        with gzip.open(os.path.join(d, "universe_2026-11-11.json.gz"), "wt") as fh:
            json.dump({"schema": 3, "asof": "2026-11-11", "rows": [
                {"ticker": "NRIM", "company": "Northrim Bancorp Inc", "sector": "Financial"}]}, fh)
        data = {"NRIM": {"info": {"sector": "Kept"}}}
        sp._fill_info(data, ["NRIM"], d)
        self.assertEqual(data["NRIM"]["info"], {"sector": "Kept", "company": "Northrim Bancorp Inc"})
        sp._fill_info(data, ["NRIM"], "/nonexistent")          # no snapshot: no change, no error


class TestHeroBadges(unittest.TestCase):
    def test_stock_page_shows_the_books_badges(self):
        r = {"info": {"company": "Century Aluminum Co"}, "series": [],
             "badges": [("NEWS: GUIDANCE CUT", "down", "x"), ("+5 PENDING", "dim", "y")]}
        html = sp.hero("CENX", r, {}, {"ticker": "CENX", "price": 36.71, "shares": 13,
                                       "avg_price": 36.38, "pnl_pct": 0.9})
        self.assertIn("NEWS: GUIDANCE CUT", html)
        self.assertIn("+5 PENDING", html)


class TestLayoutA(unittest.TestCase):
    def test_trend_arrows(self):
        vals = [10.0, 10, 10, 10, 10, 12.0]
        self.assertIn("▲ 2.00", sp.trend(vals, 1, "%.2f"))
        self.assertIn('class="gtr good"', sp.trend(vals, 1, "%.2f"))   # ROE up: away
        self.assertIn('class="gtr bad"', sp.trend(vals, -1, "%.2f"))   # P/E up: toward
        self.assertIn("→ flat", sp.trend([10.0] * 5 + [10.05], 1, "%.2f"))
        self.assertEqual(sp.trend([10.0] * 5, 1, "%.2f"), "")           # too little history

    def test_rank_trend(self):
        figs = [{"status": "rank #%d" % n} for n in (19, 9, 8, 7, 7, 6)]
        self.assertIn("▲ 13", sp.rank_trend(figs))
        self.assertIn("good", sp.rank_trend(figs))
        figs[-1]["status"] = "held, out of the top 100"
        self.assertEqual(sp.rank_trend(figs), "")

    def test_repeated_notes_fold(self):
        ev = [("2026-11-0%d" % d, "note", "fair value fell") for d in (4, 5, 6)]
        ev.append(("2026-11-05", "fill", "Bought 1 @ 2.00"))
        rows = sp.folded(ev)
        self.assertEqual([(x["k"], x["n"]) for x in rows],
                         [("note", 2), ("fill", 1), ("note", 1)])   # the fill splits the run
        rows = sp.folded(ev[:3])
        self.assertEqual((rows[0]["n"], rows[0]["first"], rows[0]["d"]),
                         (3, "2026-11-04", "2026-11-06"))

    def test_news_card_from_the_ledger(self):
        d = tempfile.mkdtemp()
        _w(os.path.join(d, "news.json"), {"ABC": [
            {"when": "2026-11-10T16:16", "headline": "ABC beats", "source": "Wire", "flags": []},
            {"when": "2026-11-11T09:00", "headline": "ABC offering", "source": "X",
             "flags": ["offering"]},
            {"when": "2026-01-01T09:00", "headline": "old", "flags": []}]})
        news = sp.news_for(d, "ABC", "2026-11-12")
        self.assertEqual([x["headline"] for x in news], ["ABC offering", "ABC beats"])
        html = sp.news_card(news)
        self.assertIn("2 headlines", html)
        self.assertIn('<span class="pill down">OFFERING</span>', html)


class TestBadgesAndComingUp(unittest.TestCase):
    def test_badges(self):
        b = _pos(thesis_watch=["roe"], deal_offer=16.25, estimate_cut=True,
                 estimate_change_pct=-12.0, lower_count=2, lower_needed=3, report_wait=True,
                 days_to_earnings=2, earnings_date="Nov 12/a")
        labels = [lbl for lbl, _, _ in aw.watch_badges(b, base="2026-11-10")]
        self.assertEqual(labels, ["THESIS 1/2", "DEAL $16.25", "EST CUT −12%", "LOWERING 2/3",
                                  "WAITS: REPORT", "REPORTS THU"])

    def test_zero_count_and_far_report_get_no_badge(self):
        self.assertEqual(aw.watch_badges(_pos(lower_count=0, days_to_earnings=30)), [])

    def test_filing_badge_only_without_a_deal(self):
        self.assertEqual([x[0] for x in aw.watch_badges(_pos(), filed={"ABC"})], ["SEC FILING"])

    def test_info_badges_in_words(self):
        labels = [x[0] for x in aw.info_badges(True, ["offering", "lawsuit"], "insiders selling",
                                               {"shares": 5, "price": 36.0})]
        self.assertEqual(labels, ["NEWS: OFFERING +1", "INSIDER SELL", "SHARED INDUSTRY",
                                  "+5 PENDING"])
        self.assertEqual(aw.info_badges(False, [], "", None), [])

    def test_coming_up_order(self):
        plan = {"generated_for": "2026-11-10", "notes": [
            "NEW: would qualify as a new position, but waits -- reported ..."],
            "positions": [_pos("AAA", days_to_earnings=2, earnings_date="Nov 12/a"),
                          _pos("BBB", thesis_watch=["debt"], exit_price=10.3),
                          _pos("CCC", days_to_earnings=0, earnings_date="Nov 10/b",
                               estimate_change_pct=-8.0)],
            "open_buys": [{"ticker": "DDD", "held": False, "days_to_earnings": 1,
                           "earnings_date": "Nov 11/a", "shares": 1, "price": 5}]}
        items = aw.coming_up(plan, [("EEE", [{"form": "SC TO-T", "date": "2026-11-09"}])])
        text = [h for _, h in items]
        self.assertIn("EEE", text[0])
        self.assertIn("BBB", text[1])
        self.assertTrue(text[2].startswith("<b>CCC</b> reports today before open"))
        self.assertIn("DDD", text[3])
        self.assertIn("Thu Nov 12 after close", text[4])
        self.assertTrue(any("2.9% under its $10.30 exit" in t for t in text))
        self.assertTrue(any("CCC</b> estimates" in t for t in text))
        self.assertTrue(any("NEW</b> would be bought" in t for t in text))

    def test_income_total(self):
        hist = [{"date": "2026-11-08"}, {"date": "2026-11-09", "income": 151.5},
                {"date": "2026-11-10", "income": 0.18}]
        self.assertEqual(aw.income_total(hist), (151.68, "2026-11-09"))
        self.assertEqual(aw.income_total([{"date": "x"}]), (0.0, None))


if __name__ == "__main__":
    unittest.main()
