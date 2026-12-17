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

    def test_sold_with_the_deal_still_open_is_kept(self):
        """DDI, 12-17: sold into its deal exit, tender open to 12-18; the entry still
        keeps the planner from buying it back, so it is not stale until the expiry passes."""
        deals = {"DDI": {"offer": 16.25, "expires": "2026-12-18"}}
        plan = {"positions": [{"ticker": "ABC"}]}
        self.assertEqual(af.stale_deals(deals, plan, "2026-12-17"), [])
        self.assertEqual(af.stale_deals(deals, plan, "2026-12-18"), [])
        self.assertEqual(af.stale_deals(deals, plan, "2026-12-19"),
                         [("DDI", "no longer held")])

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


# The notice DDI filed 2026-12-02 (exhibit (a)(5)(F) to its SC 14D9/A), trimmed.
DDI_NOTICE = ("Notice of Offer to Purchase for Cash All Outstanding American Depositary Shares "
              "of DoubleDown Interactive Co., Ltd. at US$16.25 Net Per American Depositary Share "
              "by DoubleU Games Co., Ltd. THE OFFER AND WITHDRAWAL RIGHTS WILL EXPIRE AT 5:00 "
              "P.M., NEW YORK CITY TIME, ON DECEMBER 10, 2026 (THE “EXPIRATION TIME”), "
              "UNLESS THE OFFER IS EXTENDED OR EARLIER TERMINATED. at a price of US$16.25 per ADS "
              "(equivalent to US$325.00 per Common Share), net to the tendering holder in cash.")


class TestExtract(unittest.TestCase):
    def test_ddi_notice_terms(self):
        got = af.extract(DDI_NOTICE)
        self.assertEqual(got["expiry_dates"], ["2026-12-10"])
        self.assertIn("16.25 per ADS", got["prices"])
        self.assertIn("325.00 per Common Share", got["prices"])
        self.assertNotIn("tender_sentences", got)
        self.assertNotIn("extension", got)       # "unless extended" is not an extension

    def test_extension_and_tender_count(self):
        text = ("Purchaser has extended the Expiration Time to 5:00 p.m., New York City time, on "
                "January 7, 2027. As of the prior expiration, 1,234,567 ADSs had been validly "
                "tendered and not validly withdrawn, about 61% of the ADSs sought.")
        got = af.extract(text)
        self.assertEqual(got["expiry_dates"], ["2027-01-07"])
        self.assertIn("has extended", got["extension"][0])
        self.assertIn("1,234,567", got["tender_sentences"][0])

    def test_nothing_found(self):
        self.assertEqual(af.extract("Item 9. Exhibits. Signature."), {})

    def test_excerpt_skips_the_cover(self):
        text = "UNITED STATES SECURITIES AND EXCHANGE COMMISSION cover page This Amendment No. 2 amends"
        self.assertTrue(af.body_excerpt(text).startswith("This Amendment No. 2"))


class TestReadFiling(unittest.TestCase):
    def test_reads_main_document_then_exhibits(self):
        index = {"directory": {"item": [{"name": "0001-26-1-index.html"}, {"name": "0001-26-1.txt"},
                                        {"name": "ex99.htm"}, {"name": "main.htm"}]}}
        urls = []

        def doc(url):
            urls.append(url)
            return ("cover This Amendment No. 2 adds a notice." if url.endswith("main.htm")
                    else DDI_NOTICE)
        got = af.read_filing(1799567, "0001-26-1", "main.htm", fetch=lambda u: index,
                             fetch_doc=doc, delay=0)
        self.assertEqual([u.rsplit("/", 1)[1] for u in urls], ["main.htm", "ex99.htm"])
        self.assertIn("/data/1799567/0001261/", urls[0])
        self.assertTrue(got["excerpt"].startswith("This Amendment No. 2"))
        self.assertEqual(got["facts"]["expiry_dates"], ["2026-12-10"])
        self.assertEqual(got["exhibits"][0]["document"], "ex99.htm")

    def test_read_new_once_and_retries_failures(self):
        led = {"DDI": [{"form": "SC 14D9/A", "date": "2026-12-02", "accession": "a", "cik": 1},
                       {"form": "SC 14D9", "date": "2026-11-10", "accession": "b", "cik": 1},
                       {"form": "SC TO-C", "date": "2026-11-09", "accession": "c"}]}  # no cik

        def reader(cik, acc, doc):
            if acc == "b":
                raise urllib.error.URLError("down")
            return {"facts": {}, "excerpt": acc, "exhibits": []}
        self.assertEqual(af.read_new(led, reader=reader, today="2026-12-02", log=lambda m: None), 1)
        a, b, c = led["DDI"]
        self.assertEqual(a["read"]["on"], "2026-12-02")
        self.assertNotIn("read", b)                  # tried again next run
        self.assertNotIn("read", c)                  # no CIK yet: waits for the next collect
        self.assertEqual(af.read_new(led, reader=reader, log=lambda m: None), 0)

    def test_ledger_merge_keeps_what_was_read(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "filings.json")
            af.update_ledger(p, {"DDI": [{"form": "SC 14D9", "date": "2026-11-10",
                                          "accession": "a", "read": {"facts": {}}}]}, "2026-11-11")
            led = af.update_ledger(p, {"DDI": [{"form": "SC 14D9", "date": "2026-11-10",
                                                "accession": "a", "cik": 1}]}, "2026-12-02")
            self.assertIn("read", led["DDI"][0])
            self.assertEqual(led["DDI"][0]["cik"], 1)


class TestFilingForBrief(unittest.TestCase):
    def test_recent_has_excerpt_old_has_facts_only(self):
        import agent_brief as ab
        rd = {"facts": {"expiry_dates": ["2026-12-10"]}, "excerpt": "x", "exhibits": [{}]}
        new = ab.filing_for_brief({"form": "SC 14D9/A", "date": "2026-12-02", "accession": "a",
                                   "cik": 1, "read": rd}, "2026-12-02")
        old = ab.filing_for_brief({"form": "SC 14D9", "date": "2026-11-10", "accession": "b",
                                   "read": rd}, "2026-12-02")
        self.assertEqual(new["excerpt"], "x")
        self.assertNotIn("cik", new)
        self.assertEqual(old["facts_found"]["expiry_dates"], ["2026-12-10"])
        self.assertNotIn("excerpt", old)

    def test_unread(self):
        import agent_brief as ab
        got = ab.filing_for_brief({"form": "SC 14D9", "date": "2026-12-02", "accession": "a"},
                                  "2026-12-02")
        self.assertEqual(got["says"], "not read yet")


def _subs_items(*rows):
    """Submissions JSON with (form, date, accession, items) rows."""
    s = _subs(*[r[:3] for r in rows])
    s["filings"]["recent"]["items"] = [r[3] for r in rows]
    return s


FLAGGY = _subs_items(("8-K", "2026-11-20", "r1", "4.02,9.01"),      # restatement
                     ("8-K", "2026-11-15", "r2", "2.02,9.01"),      # earnings: not a flag
                     ("NT 10-Q", "2026-11-14", "r3", ""),
                     ("8-K", "2026-10-01", "r4", "4.01"),           # auditor change
                     ("8-K", "2026-07-01", "r5", "1.03"),           # too old
                     ("10-Q", "2026-11-10", "r6", ""))


class TestRedFlags(unittest.TestCase):
    def test_picks_flag_forms_and_items(self):
        got = af.red_flag_filings(FLAGGY, "2026-09-03")
        self.assertEqual([f["accession"] for f in got], ["r1", "r3", "r4"])
        self.assertEqual(got[0]["items"], ["4.02"])
        self.assertIn("restatement", got[0]["flag"])
        self.assertEqual(got[1]["flag"], "late quarterly report")

    def test_clean_company_has_none(self):
        self.assertEqual(af.red_flag_filings(DDI, "2026-09-01"), [])

    def test_collect_fills_flags_from_the_same_fetch(self):
        calls, flags = [], {}

        def fetch(url):
            calls.append(url)
            return FLAGGY
        af.collect(["ABC"], {"ABC": 7}, "2026-10-18", fetch=fetch, delay=0, flags=flags,
                   flags_since="2026-09-03")
        self.assertEqual(len(calls), 1)
        self.assertEqual([f["accession"] for f in flags["ABC"]], ["r1", "r3", "r4"])

    def test_lines_put_new_buys_first(self):
        flags = {"HELD": af.red_flag_filings(FLAGGY, "2026-09-03")[1:2],
                 "NEWB": af.red_flag_filings(FLAGGY, "2026-09-03")[:1]}
        plan = {"items": [{"action": "place_buy", "ticker": "NEWB", "new_position": True}],
                "open_buys": []}
        lines = af.flag_lines(flags, plan)
        self.assertTrue(lines[0].startswith("NEWB: red-flag SEC filing -- 8-K item 4.02 11-20"))
        self.assertIn("a look before the buy fills", lines[0])
        self.assertNotIn("before the buy fills", lines[1])

    def test_flags_file_only_counts_for_its_day(self):
        with tempfile.TemporaryDirectory() as d:
            af.write_flags(os.path.join(d, af.FLAGS), {"ABC": [{"form": "NT 10-Q"}]}, "2026-12-02")
            self.assertIn("ABC", af.load_flags(d, "2026-12-02"))
            self.assertEqual(af.load_flags(d, "2026-12-03"), {})

    def test_telegram_section(self):
        plan = {"generated_for": "2026-12-02", "items": [], "notes": [], "refusals": [],
                "positions": []}
        text = an.summarize(plan, filing_flags=["ABC: red-flag SEC filing -- NT 10-Q."])
        self.assertIn("<b>Filings</b>", text)
        self.assertIn("ABC: red-flag", text)

    def test_web_coming_up(self):
        import agent_web as aw
        items = aw.coming_up({"positions": []}, flags={"ABC": af.red_flag_filings(FLAGGY, "2026-09-03")})
        self.assertTrue(any("red-flag SEC filing" in h and "ABC" in h for _, h in items))
