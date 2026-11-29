#!/usr/bin/env python3
"""Tests for agent_insider: parsing both Finviz page shapes, the ledger, and the tags."""

import os
import tempfile
import unittest

import agent_insider as ai

MARKET_ROW = (
    '<tr class="fv-insider-row is-buy-2 cursor-pointer"><td data-boxover-ticker="LWAY">'
    '<span class="company-ticker"><span>L</span></span><a href="stock?t=LWAY">LWAY</a></td>'
    '<td class="truncate"><a>Divisadero Street Capital Mana</a></td><td>10% Owner</td>'
    "<td>Oct 06 '26</td><td>Buy</td><td>20.80</td><td>50,000</td><td>1,040,190</td>"
    '<td>2,451,792</td><td><a href="x">Oct 06 08:35 PM</a></td></tr>')

QUOTE_ROWS = (
    '<tr class="fv-insider-row is-sale-2" valign="top"><td><a>JOHNS TIMOTHY E</a></td>'
    "<td>See Remarks</td><td>Sep 18 '26</td><td><span>Sale</span></td><td>34.74</td>"
    '<td>3,500</td><td>121,579</td><td>21,938</td><td><a>Sep 22 04:57 PM</a></td></tr>'
    '<tr class="fv-insider-row is-buy-1" valign="top"><td><a>WHITING PAUL L</a></td>'
    "<td>Director</td><td>Dec 30 '25</td><td><span>Buy</span></td><td>23.56</td>"
    '<td>16,000</td><td>376,950</td><td>103,126</td><td><a>Jan 02 04:01 PM</a></td></tr>')


def _buy(t, insider, filed, value=1000.0, role="Director"):
    return {"ticker": t, "insider": insider, "role": role, "date": filed, "kind": "Buy",
            "price": 10.0, "shares": value / 10.0, "value": value, "owned_after": 1.0,
            "filed": filed}


class TestParse(unittest.TestCase):
    def test_market_page_ticker_comes_from_the_attribute(self):
        """The visible cell reads 'LLWAY' -- logo letter plus ticker."""
        r = ai.parse_rows("<table>%s</table>" % MARKET_ROW)
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["ticker"], "LWAY")
        self.assertEqual(r[0]["insider"], "Divisadero Street Capital Mana")
        self.assertEqual((r[0]["date"], r[0]["filed"]), ("2026-10-06", "2026-10-06"))
        self.assertEqual((r[0]["price"], r[0]["shares"], r[0]["value"]),
                         (20.8, 50000.0, 1040190.0))

    def test_quote_page_rows_take_the_given_ticker(self):
        r = ai.parse_rows(QUOTE_ROWS, "HRTG")
        self.assertEqual([x["ticker"] for x in r], ["HRTG", "HRTG"])
        self.assertEqual([x["kind"] for x in r], ["Sale", "Buy"])

    def test_a_filing_in_january_for_a_december_trade_is_next_year(self):
        r = ai.parse_rows(QUOTE_ROWS, "HRTG")[1]
        self.assertEqual((r["date"], r["filed"]), ("2025-12-30", "2026-01-02"))

    def test_only_buys_are_kept(self):
        self.assertEqual([x["kind"] for x in ai.buys(ai.parse_rows(QUOTE_ROWS, "HRTG"))],
                         ["Buy"])

    def test_a_page_without_rows_parses_to_nothing(self):
        self.assertEqual(ai.parse_rows("<html>Just a moment...</html>"), [])


class TestLedgerAndTags(unittest.TestCase):
    def test_the_ledger_dedupes(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, ai.LEDGER)
        rows = [_buy("A", "X", "2026-10-01")]
        self.assertEqual(ai.update_ledger(p, rows)[1], 1)
        led, added = ai.update_ledger(p, rows + [_buy("B", "Y", "2026-10-02")])
        self.assertEqual((len(led), added), (2, 1))

    def test_recent_buys_window_and_counts(self):
        led = [_buy("A", "X", "2026-09-20"), _buy("A", "Y", "2026-10-01", 5000.0),
               _buy("A", "X", "2026-08-01"),            # too old
               _buy("B", "Z", "2026-10-07")]            # filed after asof: not yet public
        r = ai.recent_buys(led, "2026-10-06")
        self.assertEqual(sorted(r), ["A"])
        self.assertEqual((r["A"]["n"], r["A"]["insiders"], r["A"]["value"]), (2, 2, 6000.0))

    def test_tags(self):
        recent = ai.recent_buys([_buy("A", "X", "2026-10-01"), _buy("B", "X", "2026-10-01"),
                                 _buy("B", "Y", "2026-10-02")], "2026-10-06")
        self.assertEqual(ai.tag("A", recent), "insider buy")
        self.assertEqual(ai.tag("B", recent), "insiders buying")
        self.assertEqual(ai.tag("C", recent, -12.0), "insiders selling")
        self.assertEqual(ai.tag("C", recent, -3.0), "")
        self.assertEqual(ai.tag("A", recent, -50.0), "insider buy")   # a buy outranks selling

    def test_a_failed_fetch_never_fails_the_run(self):
        real = ai.fetch

        def boom(url, **kw):
            raise ai.InsiderError("403")
        ai.fetch = boom
        self.addCleanup(lambda: setattr(ai, "fetch", real))
        self.assertEqual(ai.main(["--snapshot-dir", tempfile.mkdtemp()]), 0)


if __name__ == "__main__":
    unittest.main()
