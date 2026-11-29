#!/usr/bin/env python3
"""Tests for agent_filings: SEC deal forms picked out of EDGAR's submissions feed."""

import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import agent_filings as af
import agent_notify as an


def _subs(*rows):
    """EDGAR submissions JSON with (form, date, accession) rows, newest first."""
    return {"filings": {"recent": {"form": [r[0] for r in rows],
                                   "filingDate": [r[1] for r in rows],
                                   "accessionNumber": [r[2] for r in rows]}}}


# DDI as EDGAR listed it on 2026-11-11.
DDI = _subs(("SC 13E3", "2026-11-10", "a5"), ("SC 14D9", "2026-11-10", "a4"),
            ("SC TO-C", "2026-11-09", "a3"), ("SC14D9C", "2026-11-09", "a2"),
            ("6-K", "2026-11-09", "a1"), ("SCHEDULE 13G/A", "2026-11-06", "a0"),
            ("SC TO-I", "2026-11-01", "b1"), ("DEFM14A", "2026-01-01", "old"))


class TestDealFilings(unittest.TestCase):
    def test_picks_deal_forms_only(self):
        fs = af.deal_filings(DDI, "2026-09-27")
        self.assertEqual([f["form"] for f in fs], ["SC 14D9", "SC 13E3", "SC14D9C", "SC TO-C"])

    def test_buyback_tender_is_not_a_deal(self):
        self.assertNotIn("SC TO-I", af.DEAL_FORMS)

    def test_old_filings_are_left_out(self):
        self.assertFalse([f for f in af.deal_filings(DDI, "2026-09-27") if f["accession"] == "old"])

    def test_empty_feed(self):
        self.assertEqual(af.deal_filings({}, "2026-01-01"), [])


class TestLedgerAndAlerts(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, af.LEDGER)

    def test_merge_dedupes_and_ages_out(self):
        af.update_ledger(self.path, {"DDI": af.deal_filings(DDI, "2025-01-01")}, "2026-11-11")
        led = af.update_ledger(self.path, {"DDI": af.deal_filings(DDI, "2026-11-10")},
                               "2026-11-11")
        self.assertEqual(len(led["DDI"]), 4)           # DEFM14A from January aged out

    def test_alert_only_without_a_deals_entry(self):
        led = af.update_ledger(self.path, {"DDI": af.deal_filings(DDI, "2026-09-27")},
                               "2026-11-11")
        self.assertEqual([t for t, _ in af.alerts(led, ["DDI", "ABC"], {}, "2026-11-11")],
                         ["DDI"])
        self.assertEqual(af.alerts(led, ["DDI"], {"DDI": {"offer": 16.25}}, "2026-11-11"), [])

    def test_alert_ends_after_recent_days(self):
        led = af.update_ledger(self.path, {"DDI": af.deal_filings(DDI, "2026-09-27")},
                               "2026-11-11")
        self.assertEqual(af.alerts(led, ["DDI"], {}, "2027-01-15"), [])

    def test_alert_text(self):
        text = af.alert_text("DDI", af.deal_filings(DDI, "2026-09-27"))
        self.assertIn("SC 14D9 11-10", text)
        self.assertIn("deals.json", text)


class TestCollect(unittest.TestCase):
    def test_skips_unknown_and_failed(self):
        def fetch(url):
            if "0000000002" in url:
                raise urllib.error.URLError("boom")
            return DDI
        logs = []
        found = af.collect(["DDI", "BAD", "NOPE"], {"DDI": 1, "BAD": 2}, "2026-09-27",
                           fetch=fetch, delay=0, log=logs.append)
        self.assertEqual(list(found), ["DDI"])
        self.assertTrue(any("BAD skipped" in m for m in logs))

    def test_cik_map_cached_and_refreshed(self):
        d = tempfile.mkdtemp()
        calls = []

        def fetch(url):
            calls.append(url)
            return {"0": {"ticker": "ddi", "cik_str": 1799567}}
        self.assertEqual(af.cik_map(d, "2026-11-11", fetch=fetch), {"DDI": 1799567})
        af.cik_map(d, "2026-11-12", fetch=fetch)
        self.assertEqual(len(calls), 1)                 # cached within a week
        af.cik_map(d, "2026-11-20", fetch=fetch)
        self.assertEqual(len(calls), 2)

    def test_failed_refresh_keeps_the_cache(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, af.TICKERS_CACHE), "w") as fh:
            json.dump({"fetched": "2026-01-01", "ciks": {"DDI": 1}}, fh)

        def fetch(url):
            raise urllib.error.URLError("down")
        self.assertEqual(af.cik_map(d, "2026-11-11", fetch=fetch), {"DDI": 1})

    def test_user_agent_from_env(self):
        with mock.patch.dict(os.environ, {"SEC_USER_AGENT": "me x@y.z"}):
            self.assertEqual(af.user_agent(), "me x@y.z")
        with mock.patch.dict(os.environ, {"SEC_USER_AGENT": ""}), \
                mock.patch.object(an, "_dotenv", return_value={}):
            self.assertEqual(af.user_agent(), af.DEFAULT_USER_AGENT)
        with mock.patch.dict(os.environ, {"SEC_USER_AGENT": ""}), \
                mock.patch.object(an, "_dotenv", return_value={"SEC_USER_AGENT": "f a@b.c"}):
            self.assertEqual(af.user_agent(), "f a@b.c")


class TestNotifyLine(unittest.TestCase):
    def test_deal_alerts_section(self):
        plan = {"generated_for": "2026-11-11", "items": [], "notes": [], "refusals": [],
                "positions": []}
        text = an.summarize(plan, deal_alerts=["DDI: SEC deal filing (SC 14D9 11-10)."])
        self.assertIn("<b>Deals</b>", text)
        self.assertIn("DDI: SEC deal filing", text)


class TestStaleDeals(unittest.TestCase):
    PLAN = {"positions": [{"ticker": "DDI"}, {"ticker": "ABC"}],
            "open_buys": [{"ticker": "NEW"}]}

    def test_held_and_unexpired_is_not_stale(self):
        deals = {"DDI": {"offer": 16.25, "expires": "2026-12-10"}, "NEW": {"offer": 5}}
        self.assertEqual(af.stale_deals(deals, self.PLAN, "2026-11-12"), [])
        self.assertEqual(af.stale_deals(deals, self.PLAN, "2026-12-10"), [])   # expiry day

    def test_sold_or_expired_is_stale(self):
        deals = {"DDI": {"offer": 16.25, "expires": "2026-12-10"}, "OLD": {"offer": 9}}
        self.assertEqual(af.stale_deals(deals, self.PLAN, "2026-12-11"),
                         [("DDI", "deal expired 2026-12-10"), ("OLD", "no longer held")])
        self.assertIn("Remove it", af.stale_text("OLD", "no longer held"))

    def test_coming_up_and_telegram(self):
        import agent_web as aw
        items = aw.coming_up({"positions": []}, [], [("DDI", "no longer held")])
        self.assertIn("<b>DDI</b> deals.json entry is stale (no longer held)", items[0][1])
        with mock.patch.object(af, "load_deals", return_value={"OLD": {"offer": 9}}), \
                mock.patch.object(af, "load_ledger", return_value={}):
            lines = an._deal_alerts({"generated_for": "2026-11-12", "positions": []}, "/x")
        self.assertEqual(lines, [af.stale_text("OLD", "no longer held")])


if __name__ == "__main__":
    unittest.main()
