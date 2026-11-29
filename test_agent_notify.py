#!/usr/bin/env python3
"""Tests for agent_notify: it must say something every day, and never break a run."""

import json
import os
import unittest
import urllib.parse

import agent_notify as an


def _plan(**over):
    p = {"generated_for": "2026-10-05", "snapshot": "2026-10-05", "snapshot_age_days": 0,
         "account_value": 3282.67, "cash": 426.50, "slot": 410.33,
         "items": [], "notes": [], "refusals": []}
    p.update(over)
    return p


class TestSummary(unittest.TestCase):
    def test_a_quiet_day_says_so(self):
        t = an.summarize(_plan())
        self.assertIn("Nothing to do", t)
        self.assertIn("Mon Oct 5", t)
        self.assertIn("Account $3,283", t)
        self.assertIn("No orders.", t)
        self.assertTrue(t.endswith(an.REPORT_URL))

    def test_benchmark_line(self):
        perf = {"start": "2026-09-15", "pct": {"Book": -2.04, "SPY": 2.3, "IWN": -2.03}}
        t = an.summarize(_plan(), perf=perf)
        self.assertIn("Since 09-15: book -2.0% \u00b7 SPY +2.3% \u00b7 IWN -2.0%", t)

    def test_no_benchmark_line_without_a_span(self):
        self.assertNotIn("Since", an.summarize(_plan(), perf={}))

    def test_closed_trades_lead_the_plan(self):
        closed = [{"ticker": "FRO", "shares": 4, "pnl": 83.48, "return_pct": 45.2, "days": 40,
                   "reason": "fair-value exit"}]
        t = an.summarize(_plan(), closed=closed)
        self.assertIn("FRO 4 sh: +83.48 (+45.2%) in 40 days, fair-value exit", t)
        self.assertLess(t.index("Closed:"), t.index("Today"))

    def test_no_closed_block_on_a_quiet_day(self):
        self.assertNotIn("Closed:", an.summarize(_plan(), closed=[]))

    def test_items_are_listed(self):
        t = an.summarize(_plan(items=[
            {"action": "place_buy", "ticker": "HRTG", "shares": 1, "limit_price": 33.49},
            {"action": "cancel", "ticker": "FRO", "rule": "exit below fair value"}]))
        self.assertIn("Two orders planned", t)
        self.assertIn("Limit buy 1 HRTG @ $33.49 \u00b7 $33.49", t)
        self.assertIn("Top-up at the close \u2014 not sent \u00b7 dry run", t)
        self.assertIn("Plan: Cancel open order FRO", t)

    def test_new_positions_and_break_sales_carry_their_reason(self):
        t = an.summarize(_plan(items=[
            {"action": "place_buy", "ticker": "SLDE", "shares": 17, "limit_price": 23.55,
             "new_position": True, "rule": "NEW POSITION: Utilities, new to the book"},
            {"action": "place_sell", "ticker": "KSPI", "shares": 4, "limit_price": 91.7,
             "reason": "thesis_break", "rule": "THESIS BREAK confirmed (roe)"},
            {"action": "place_buy", "ticker": "HRTG", "shares": 1, "limit_price": 33.49,
             "rule": "plain top-up"}]))
        self.assertIn("<b>NEW POSITION: Utilities, new to the book</b>", t)
        self.assertIn("<b>Thesis-break exit, day order \u00b7 failed roe</b>", t)
        self.assertNotIn("plain top-up", t)
        self.assertNotIn("<b>Top-up", t)

    def test_live_orders_say_placed_and_their_status(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "results_2026-10-05.json"), "w") as fh:
            json.dump({"results": [{"ref_id": "r1", "verified": True}], "unverified": [],
                       "not_sent": []}, fh)
        t = an.summarize(_plan(items=[{"action": "place_sell", "ticker": "APAM", "shares": 14,
                                        "limit_price": 48.38, "time_in_force": "gtc",
                                        "ref_id": "r1", "rule": "no open exit; sell the full "
                                        "position at fair value 48.38"}]),
                         mode="live", run_dir=d)
        self.assertIn("Placed limit sell 14 APAM @ $48.38 GTC \u00b7 $677.32", t)
        self.assertIn("Fair-value exit \u2014 placed \u00b7 working", t)

    def test_refusals_come_before_the_plan(self):
        t = an.summarize(_plan(refusals=["snapshot is 6 days old"],
                               items=[{"action": "place_buy", "ticker": "X", "shares": 1,
                                       "limit_price": 1.0}]))
        self.assertLess(t.index("REFUSED"), t.index("Limit buy 1 X"))

    def test_a_failed_auth_names_the_fix(self):
        t = an.summarize(_plan(), failed_step="auth", run_dir="/runs/2026-10-08")
        self.assertIn("claude auth login", t)
        import tempfile
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "run.log"), "w") as fh:
            fh.write("13:47:54    auth: FAILED -- CONNECTOR: isn't available\n")
        t = an.summarize(_plan(), failed_step="auth", run_dir=d)
        self.assertIn("The sign-in works", t)
        self.assertNotIn("claude auth login", t)

    def test_a_failed_step_replaces_everything(self):
        t = an.summarize(_plan(), failed_step="fetch", run_dir="/runs/2026-10-05")
        self.assertTrue(t.startswith("<b>RUN FAILED</b> at fetch"))
        self.assertNotIn("Nothing to do", t)

    def test_unverified_orders_are_named_on_a_failed_execute(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "results_2026-10-05.json"), "w") as fh:
            json.dump({"unverified": [{"action": "place_sell", "ticker": "FRO",
                                       "ref": "r9", "problem": "not found at the broker"}],
                       "not_sent": [{"action": "place_buy", "ticker": "HRTG"}]}, fh)
        t = an.summarize(_plan(), failed_step="execute", run_dir=d)
        self.assertIn("NOT confirmed", t)
        self.assertIn("place_sell FRO: not found at the broker", t)
        self.assertIn("Not sent:</b> place_buy HRTG", t)
        self.assertIn("by hand", t)

    def test_every_note_is_included_with_urgent_ones_marked(self):
        t = an.summarize(_plan(notes=[
            "GPOR: actionable, but 56.11 of room buys no whole share at 154.99.",
            "KSPI: THESIS BREAK -- ROE 4.00% below the 10% floor.",
            "TNK: fair value fell to 120.00, 8.0% below the standing exit. NOT lowered."]))
        self.assertIn("GPOR: slot room under one share", t)     # routine notes folded
        self.assertIn("<b>KSPI: THESIS BREAK", t)               # urgent ones bolded, whole
        self.assertLess(t.index("KSPI: THESIS"), t.index("GPOR: slot"))

    def test_percent_signs_and_angle_brackets_survive_html_mode(self):
        t = an.summarize(_plan(notes=["X: margin 4% < the 5% floor"]))
        self.assertIn("&lt;", t)
        self.assertNotIn("4% < the", t)

    def test_the_positions_table_is_rendered(self):
        t = an.summarize(_plan(positions=[
            {"ticker": "GPOR", "shares": 2, "avg_price": 179.2, "price": 154.99,
             "buy_below": 234.36, "fair": 312.48, "vs_buy_below_pct": 33.9,
             "runway_pct": 101.6, "pnl_pct": -13.5, "remaining": 56.11,
             "actionable": True, "in_snapshot": True}]))
        self.assertIn("<pre>", t)
        self.assertIn("GPOR    154.99 -13.5%  +102%", t)

    def test_table_is_sorted_by_upside_and_marks_shared_industries(self):
        book = [dict(ticker=t, price=10.0, fair=20.0, runway_pct=r, pnl_pct=0.0,
                     industry_group=g, in_snapshot=True)
                for t, r, g in (("TNK", 53.0, "Oil"), ("GPOR", 94.0, "Oil"),
                                ("UHS", 69.0, "Med"))]
        t = an.summarize(_plan(positions=book))
        self.assertLess(t.index("GPOR"), t.index("UHS"))
        self.assertLess(t.index("UHS"), t.index("TNK"))
        self.assertIn("GPOR\u2022", t)
        self.assertNotIn("UHS\u2022", t)
        self.assertIn("shares an industry: Oil (GPOR, TNK)", t)
        for line in t.split("<pre>")[1].split("</pre>")[0].split("\n"):
            self.assertLessEqual(len(line.replace("&amp;", "&")), 30)

    def test_working_buys_and_the_tiles(self):
        plan = _plan(account_value=4968.27, cash=2743.34,
                     open_buys=[{"ticker": "YALA", "shares": 75, "price": 5.44, "held": False}],
                     items=[{"action": "place_buy", "ticker": "APAM", "shares": 14,
                             "limit_price": 35.0}])
        hist = [{"date": "2026-10-05", "flow": 1700.0}]
        t = an.summarize(plan, mode="live", history=hist)
        self.assertIn("One buy placed", t)
        self.assertIn("Account $4,968 \u00b7 $1,700 deposited today", t)
        self.assertIn("Free cash $1,845 \u00b7 $898 held for buys", t)
        import agent_web
        self.assertIn("Slots 0/%d \u00b7 +2 buys pending" % agent_web.SLOT_COUNT, t)
        self.assertIn("Working: APAM 14 @ 35.00, YALA 75 @ 5.44", t)

    def test_insider_tags(self):
        plan = _plan(positions=[dict(ticker="GPOR", price=10.0, fair=20.0, runway_pct=90.0,
                                     pnl_pct=1.0, in_snapshot=True)],
                     items=[{"action": "place_buy", "ticker": "APAM", "shares": 1,
                             "limit_price": 35.0}])
        t = an.summarize(plan, tags={"GPOR": "insiders selling", "APAM": "insider buy"})
        self.assertIn("Limit buy 1 APAM @ $35.00 \u00b7 $35.00 [insider buy]", t)
        self.assertIn("Insiders: GPOR insiders selling", t)
        self.assertNotIn("Insiders:", an.summarize(plan))

    def test_news_only_flags_and_big_moves(self):
        plan = _plan(positions=[
            dict(ticker="GPOR", price=10.0, fair=20.0, runway_pct=90.0, pnl_pct=1.0,
                 change_pct=-7.2, in_snapshot=True),
            dict(ticker="UHS", price=10.0, fair=20.0, runway_pct=60.0, pnl_pct=1.0,
                 change_pct=0.4, in_snapshot=True)])
        news = {"GPOR": {"flagged": [], "flags": [], "latest": None,
                         "today": [{"headline": "Gulfport cuts output", "when": "x"}]},
                "UHS": {"flagged": [{"flags": ["investigation"], "when": "x",
                                     "headline": "DOJ probe into UHS"}],
                        "flags": ["investigation"], "latest": None, "today": []}}
        t = an.summarize(plan, news=news)
        self.assertIn("GPOR -7.2% today: Gulfport cuts output", t)
        self.assertIn("UHS [investigation] DOJ probe into UHS", t)
        quiet = {"UHS": {"flagged": [], "flags": [], "today": [], "latest": {"headline": "x"}}}
        self.assertNotIn("<b>News</b>", an.summarize(plan, news=quiet))

    def test_the_analyst_note_follows_the_tiles(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "analyst_2026-10-05.json"), "w") as fh:
            json.dump({"headline": "Cash is the biggest exposure", "kind": "daily",
                       "watch": [{"ticker": "UHS", "why": "earnings date stale"}],
                       "rule_suggestions": [{"rule": "x"}], "observations": [],
                       "questions": []}, fh)
        t = an.summarize(_plan(), run_dir=d)
        self.assertIn("<b>Analyst:</b> Cash is the biggest exposure", t)
        self.assertIn("UHS: earnings date stale", t)
        self.assertIn("1 rule suggestion on the page", t)
        self.assertLess(t.index("Analyst"), t.index("Today"))
        self.assertNotIn("Analyst", an.summarize(_plan(), run_dir=tempfile.mkdtemp()))

    def test_closed_trade_totals(self):
        trades = [{"pnl": 10.0, "return_pct": 5.0, "days": 3, "reason": "a"},
                  {"pnl": -4.0, "return_pct": -2.0, "days": 3, "reason": "a"}]
        self.assertIn("Closed trades: 2 \u00b7 1 won \u00b7 +6.00",
                      an.summarize(_plan(), trades=trades))

    def test_a_name_missing_from_the_snapshot_still_has_a_row(self):
        t = an.summarize(_plan(positions=[
            {"ticker": "HRTG", "shares": 11, "avg_price": 34.57, "in_snapshot": False}]))
        self.assertIn("HRTG*", t)      # starred: unmanaged today, not a quiet zero

    def test_truncation_closes_an_open_pre_block(self):
        rows = [{"ticker": "T%03d" % i, "shares": 1, "avg_price": 1.0, "price": 1.0,
                 "buy_below": 1.0, "fair": 1.0, "vs_buy_below_pct": 0.0,
                 "runway_pct": 0.0, "pnl_pct": 0.0, "remaining": 0.0,
                 "actionable": False, "in_snapshot": True} for i in range(400)]
        sent = {}

        class R:
            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                return False

            def read(self_):
                return b'{"ok": true}'

        def opener(req, timeout=None):
            sent["body"] = req.data.decode()
            return R()

        an.send(an.summarize(_plan(positions=rows)), token="t", chat_id="c", opener=opener)
        body = urllib.parse.unquote_plus(sent["body"])
        self.assertEqual(body.count("<pre>"), body.count("</pre>"))
        self.assertIn("truncated", body)

    def test_stale_snapshot_age_is_shown(self):
        t = an.summarize(_plan(snapshot="2026-09-29", snapshot_age_days=6))
        self.assertIn("Snapshot 2026-09-29 is 6 days old", t)

    def test_live_mode_is_visible(self):
        self.assertIn("(live)", an.summarize(_plan(), mode="live"))


class TestSend(unittest.TestCase):
    def setUp(self):
        # Never the real .env: on the VM it holds live credentials, and these tests would
        # send real messages.
        real = an._dotenv
        an._dotenv = lambda path=None: {}
        self.addCleanup(lambda: setattr(an, "_dotenv", real))

    def test_missing_credentials_raise_rather_than_send(self):
        with self.assertRaises(an.NotifyError):
            an.send("hi", token="", chat_id="")

    def test_a_long_message_is_truncated_to_the_limit(self):
        sent = {}

        class R:
            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                return False

            def read(self_):
                return b'{"ok": true}'

        def opener(req, timeout=None):
            sent["body"] = req.data.decode()
            return R()

        an.send("x" * 9000, token="t", chat_id="c", opener=opener)
        self.assertLessEqual(len(sent["body"]), an.MAX_MESSAGE * 3 + 200)
        self.assertIn("truncated", sent["body"])

    def test_a_refusing_api_is_an_error_not_a_silent_success(self):
        class R:
            def __enter__(self_):
                return self_

            def __exit__(self_, *a):
                return False

            def read(self_):
                return b'{"ok": false, "description": "chat not found"}'

        with self.assertRaises(an.NotifyError) as c:
            an.send("hi", token="t", chat_id="c", opener=lambda *a, **k: R())
        self.assertIn("chat not found", str(c.exception))

    def test_the_token_is_redacted_from_errors(self):
        import urllib.error

        def boom(req, timeout=None):
            raise urllib.error.URLError("failed calling /botSECRET123/sendMessage")

        with self.assertRaises(an.NotifyError) as c:
            an.send("hi", token="SECRET123", chat_id="c", opener=boom)
        self.assertNotIn("SECRET123", str(c.exception))
        self.assertIn("<token>", str(c.exception))


class TestNeverFailsTheRun(unittest.TestCase):
    def setUp(self):
        # Never the real .env: on the VM it holds live credentials, and these tests would
        # send real messages.
        real = an._dotenv
        an._dotenv = lambda path=None: {}
        self.addCleanup(lambda: setattr(an, "_dotenv", real))

    def test_main_returns_zero_when_sending_fails(self):
        import os
        old = {k: os.environ.pop(k, None) for k in ("TELEGRAM_BOT_TOKEN",
                                                    "TELEGRAM_CHAT_ID")}
        try:
            rc = an.main(["--failed-step", "fetch"])
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v
        self.assertEqual(rc, 0)

    def test_a_missing_plan_file_still_produces_a_message(self):
        rc = an.main(["--plan", "/nonexistent/plan.json", "--print-only"])
        self.assertEqual(rc, 0)


class TestDotenv(unittest.TestCase):
    def test_reads_keys_from_a_dotenv_file(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        p = os.path.join(d, ".env")
        with open(p, "w") as fh:
            fh.write("# comment\nTELEGRAM_BOT_TOKEN='abc:123'\nexport TELEGRAM_CHAT_ID=42\nJUNK\n")
        self.assertEqual(an._dotenv(p), {"TELEGRAM_BOT_TOKEN": "abc:123",
                                         "TELEGRAM_CHAT_ID": "42"})

    def test_a_missing_file_is_empty(self):
        self.assertEqual(an._dotenv("/nonexistent/.env"), {})


if __name__ == "__main__":
    unittest.main()
