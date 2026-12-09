#!/usr/bin/env python3
"""Tests for agent_news: the headline table, keyword flags, the ledger, and summaries."""

import json
import os
import tempfile
import unittest

import agent_news as an

PAGE = (
    '<table id="news-table" class="news-table" data-ticker="ACME">'
    '<tr class="cursor-pointer"><td width="130">Sep-17-26 07:07AM</td><td>'
    '<div class="news-link-left"><a class="tab-link-news" href="/news/1">'
    '  Acme prices $50 million public offering  </a></div>'
    '<div class="news-link-right"><span>(PR Newswire)</span></div></td></tr>'
    '<tr class="cursor-pointer"><td>04:15PM</td><td>'
    '<div class="news-link-left"><a class="tab-link-news" href="/news/2">Acme reports Q2 results'
    '</a></div><div class="news-link-right"><span>(Business Wire)</span></div></td></tr>'
    '<tr><td>04:29PM</td><td>Loading…</td></tr>'
    '</table>')


class TestParse(unittest.TestCase):
    def test_rows_and_inherited_dates(self):
        n = an.parse_news(PAGE, "acme")
        self.assertEqual([r["when"] for r in n], ["2026-09-17T07:07", "2026-09-17T16:15"])
        self.assertEqual(n[0]["headline"], "Acme prices $50 million public offering")
        self.assertEqual((n[0]["source"], n[0]["ticker"]), ("PR Newswire", "ACME"))

    def test_no_table_no_news(self):
        self.assertEqual(an.parse_news("<html>blocked</html>", "X"), [])


class TestFlags(unittest.TestCase):
    CASES = {
        "Acme prices $50 million public offering": ["offering"],
        "Acme cuts full-year guidance": ["guidance cut"],
        "Acme lowers 2026 outlook": ["guidance cut"],
        "Acme CEO to step down": ["exec exit"],
        "Acme announces SEC investigation": ["investigation"],
        "Shareholder Alert: class action filed against Acme": ["lawsuit"],
        "Acme to restate prior financial statements": ["restatement"],
        "Acme files notification of late filing": ["late filing"],
        "Auditor raises going concern doubt at Acme": ["going concern"],
        "Acme suspends quarterly dividend": ["dividend cut"],
        "Acme files for Chapter 11": ["bankruptcy"],
        "Acme receives Nasdaq notice of non-compliance with listing rule": ["delisting"],
        "Acme agrees to be acquired by Big Co for $30 per share": ["takeover"],
        "Big Co launches tender offer for Acme": ["takeover"],
        # Not flags: the company buying, ordinary results, raised guidance.
        "Acme acquires Widget Inc": [],
        "Acme reports record results": [],
        "Acme raises full-year guidance": [],
        "Northrim Earns $15.3 Million, or $0.68 Per Diluted Share": [],
        "Acme warns of shareholder dilution": ["offering"],
        "Northrim Signs Definitive Agreement to Acquire PBCO": [],
        # Real false alarms from the 2026-10-07 backtest.
        "Copart Announces Commencement of Tender Offer to Acquire ACV": [],
        "Smith & Nephew Plc Announces Cash Tender Offer for 2030 Bonds Up To $250m": [],
        "Manulife Financial Corporation Prices U.S. Public Offering of Subordinated Notes": [],
        "TORM plc announces secondary public offering of its class A common shares by a selling "
        "shareholder": [],
        "Torm Shares Fall 6.3% After Major Shareholder Launches Secondary Offering": [],
        "Birkenstock Shares Fall as Discounted Secondary Offering Pressures Stock": [],
        "SMCI Clears Senior Management In Export Control Investigation, Finds No Evidence": [],
        "Micron, SuperMicro, HPE Face ITC Investigation Over Netlist Patent Infringement Claims": [],
        "Premarket Movers: OPCH, CEG Stocks Jump On Buyout Talks, Nuclear Deal NKE Slides": [],
        "PayPal Stock Crashes 18% After Stripe and Advent Abandon $50 Billion Buyout": [],
        "PayPal's New CEO Rejects $50B Buyout to Pursue High-Stakes Transformation": [],
        "Fortuna Mining's Growth Is Built In, So Why Is Its Stock Priced For A Buyout?": [],
        "Delivery Hero Cancels CEO Exit Plans Due to Uber's Takeover Bid": [],
        # Real events from the same window that must still flag.
        "PTC Rallies Premarket After Schneider Electric Agrees To $22.6B Buyout": ["takeover"],
        "Lululemon Cuts Outlook Again After Another Tough Quarter": ["guidance cut"],
        "HDFC Bank Hits 30-Month Low as CEO Exit Deepens Overhang": ["exec exit"],
        "Star Bulk Carriers Corp. Announcement Offering Price Range for the Equity Offering": [
            "offering"],
        "Acme prices $200 million convertible notes offering": ["offering"],
    }

    def test_cases(self):
        for headline, want in self.CASES.items():
            self.assertEqual(an.flags(headline), want, headline)

    def test_a_tender_offer_is_a_takeover_only_on_the_targets_page(self):
        h = "Copart Extends $10.50-Per-Share Tender Offer For ACV"
        self.assertEqual(an.flags(h, "Copart Inc"), [])
        self.assertEqual(an.flags(h, "ACV Auctions Inc"), ["takeover"])

    def test_a_headline_about_another_company_flags_nothing(self):
        # SMCI's page, 2026-12-08: Nvidia's troubles showed up as SMCI's red flags.
        smci = "Super Micro Computer Inc"
        self.assertEqual(an.flags("NVIDIA misses filing deadline as investigation widens",
                                  smci, "SMCI"), [])
        self.assertEqual(an.flags("Nvidia delays quarterly filing, citing CEO Jensen "
                                  "Huang's affairs with employees", smci, "SMCI"), [])
        self.assertEqual(an.flags("Super Micro delays annual report filing", smci, "SMCI"),
                         ["late filing"])
        self.assertEqual(an.flags("Supermicro faces DOJ probe", smci, "SMCI"),
                         ["investigation"])
        self.assertEqual(an.flags("SMCI shares slide on DOJ probe", smci, "SMCI"),
                         ["investigation"])
        # No company known (old rows, tests): flag on the words alone, as before.
        self.assertEqual(an.flags("NVIDIA misses filing deadline as investigation widens"),
                         ["investigation"])

    def test_ticker_lists_and_backed_off_deals_flag_nothing(self):
        self.assertEqual(an.flags("NVDA, AMD, MU, SMCI Slide Overnight: Retail Weighs DOJs "
                                  "Move To Subpoena Nvidia In China Chip-Smuggling Probes",
                                  "Super Micro Computer Inc", "SMCI"), [])
        self.assertEqual(an.flags("Why SoftBank weighed a US$1 trillion SK Hynix buyout "
                                  "before backing off", "SK Hynix Inc ADR", "SKHY"), [])
        # Two tickers are not a round-up; capitals in prose are not tickers.
        self.assertEqual(an.flags("SMCI, NVDA face DOJ probe", "Super Micro Computer Inc",
                                  "SMCI"), ["investigation"])
        self.assertEqual(an.flags("SEC opens probe into Acme"), ["investigation"])

    def test_ledger_rows_are_flagged_again_on_every_update(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, an.LEDGER)
            with open(p, "w") as fh:
                json.dump({"SMCI": [{"ticker": "SMCI", "when": "2026-12-07T09:00",
                                     "headline": "NVIDIA misses filing deadline as "
                                                 "investigation widens",
                                     "company": "Super Micro Computer Inc",
                                     "flags": ["investigation"]}]}, fh)
            led = an.update_ledger(p, [], "2026-12-08")
        self.assertEqual(led["SMCI"][0]["flags"], [])

    def test_company_name_from_the_page_title(self):
        self.assertEqual(an.company_name(
            "<title>HRTG - Heritage Insurance Holdings Inc Stock Price and Quote</title>"),
            "Heritage Insurance Holdings Inc")
        self.assertEqual(an.company_name("<html></html>"), "")


class TestLedger(unittest.TestCase):
    def test_merge_dedupe_and_forget(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, an.LEDGER)
        old = {"ticker": "ACME", "when": "2026-07-01T09:00", "headline": "old", "source": ""}
        an.update_ledger(p, an.parse_news(PAGE, "ACME") + [old], "2026-09-18")
        led = an.update_ledger(p, an.parse_news(PAGE, "ACME"), "2026-09-18")
        self.assertEqual(len(led["ACME"]), 2)                     # deduped; July dropped
        self.assertEqual(led["ACME"][1]["flags"], ["offering"])

    def test_summary(self):
        d = tempfile.mkdtemp()
        led = an.update_ledger(os.path.join(d, an.LEDGER), an.parse_news(PAGE, "ACME"),
                               "2026-09-18")
        s = an.summary(led, "ACME", "2026-09-18")
        self.assertEqual(s["flags"], ["offering"])
        self.assertEqual(s["latest"]["headline"], "Acme reports Q2 results")
        self.assertEqual(s["today"], [])
        self.assertEqual(an.summary(led, "ACME", "2026-09-17")["today"][0]["headline"],
                         "Acme reports Q2 results")
        late = an.summary(led, "ACME", "2026-10-20")              # past both windows
        self.assertEqual((late["flags"], late["latest"]), ([], None))

    def test_collect_reads_each_page_once_and_survives_a_failure(self):
        import agent_insider as ai
        calls = []

        def fetch(url):
            calls.append(url)
            if "BAD" in url:
                raise ai.InsiderError("403")
            return PAGE
        news, buys = an.collect(["ACME", "BAD"], fetch=fetch, delay=0, log=lambda *a: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(news), 2)

    def test_main_never_fails(self):
        self.assertEqual(an.main(["--plan", "/nonexistent.json"]), 0)


if __name__ == "__main__":
    unittest.main()
