#!/usr/bin/env python3
"""Tests for agent_capture: the refusals, the ticker, and the column order.

Three failures here would corrupt history rather than stop it, so each has a test: a ticker
read from cell text renames companies, a moved column silently changes what a number means,
and a short capture looks exactly like a complete one afterwards.
"""

import gzip
import json
import os
import tempfile
import unittest

import agent_capture as ac
import universe_source as src

HEADER = "<tr>" + "".join("<th>%s</th>" % h for h in ac.EXPECTED) + "</tr>"


def _row(ticker="ABC", **over):
    vals = {
        "Ticker": "A" + ticker,          # the logo fallback letter the parser must ignore
        "Company": "Abc Corp", "Sector": "Financial", "Industry": "Insurance",
        "Country": "USA", "Market Cap": "1.03B", "P/E": "8.54", "Forward P/E": "6.18",
        "PEG": "0.90", "P/S": "1.20", "P/B": "2.10", "Dividend": "3.10%",
        "EPS This Y": "19.53%", "EPS Next Y": "8.00%", "EPS Next 5Y": "6.50%",
        "Sales Past 5Y": "11.00%", "Insider Own": "4.10%", "Insider Trans": "-12.50%",
        "Inst Own": "62.40%", "ROA": "7.80%", "ROE": "25.10%",
        "ROIC": "13.90%", "Curr R": "1.80", "LTDebt/Eq": "0.20", "Debt/Eq": "0.30",
        "Gross M": "44.00%", "Oper M": "21.00%", "Profit M": "15.00%", "Beta": "0.85",
        "ATR": "1.12", "Volatility W": "3.40%", "Volatility M": "2.95%",
        "SMA200": "-4.20%", "52W High": "-18.00%", "52W Low": "22.00%", "RSI": "41.20",
        "Avg Volume": "330.46K", "Price": "33.49", "Change %": "0.47%", "Volume": "412,330",
        "Earnings": "Nov 05/a", "EV/EBITDA": "7.42",
    }
    vals.update(over)
    tds = "".join("<td>%s</td>" % vals[h] for h in ac.EXPECTED)
    return '<tr data-boxover-ticker="%s">%s</tr>' % (ticker, tds)


def _page(rows=("ABC",), with_header=True):
    body = (HEADER if with_header else "") + "".join(_row(t) for t in rows)
    return '<html><table class="screener_table">%s</table></html>' % body


def _probe(total=3384):
    return '<div>#1 / %s Total</div>' % "{:,}".format(total) + _page()


class TestParseTotal(unittest.TestCase):
    def test_reads_the_universe_size(self):
        self.assertEqual(ac.parse_total("#1 / 3,384 Total"), 3384)

    def test_missing_total_refuses(self):
        with self.assertRaises(ac.CaptureError) as c:
            ac.parse_total("<html>Just a moment...</html>")
        self.assertIn("layout changed", str(c.exception))

    def test_tiny_universe_refuses(self):
        with self.assertRaises(ac.CaptureError) as c:
            ac.parse_total("#1 / 120 Total")
        self.assertIn("throttle", str(c.exception))


class TestPagePlan(unittest.TestCase):
    def test_pages_are_one_based_and_twenty_apart(self):
        self.assertEqual(ac.plan_pages(45), [1, 21, 41])

    def test_exact_multiple(self):
        self.assertEqual(ac.plan_pages(40), [1, 21])


class TestParsePage(unittest.TestCase):
    def test_ticker_comes_from_the_attribute_not_the_cell(self):
        """The cell reads 'AABC' because of the logo letter; the attribute says ABC."""
        rows = ac.parse_page(_page(["ABC"]), "2026-10-05")
        self.assertEqual(rows[0]["ticker"], "ABC")

    def test_a_row_without_the_attribute_refuses(self):
        html = _page(["ABC"]).replace('data-boxover-ticker="ABC"', "")
        with self.assertRaises(ac.CaptureError) as c:
            ac.parse_page(html, "2026-10-05")
        self.assertIn("data-boxover-ticker", str(c.exception))

    def test_percents_become_percent_numbers(self):
        r = ac.parse_page(_page(), "2026-10-05")[0]
        self.assertEqual(r["roe_pct"], 25.10)
        self.assertEqual(r["profit_margin_pct"], 15.00)
        self.assertEqual(r["sma200_pct"], -4.20)

    def test_volatility_columns(self):
        """ATR is in dollars; Finviz's Volatility W/M are percents of price."""
        r = ac.parse_page(_page(), "2026-10-05")[0]
        self.assertEqual(r["atr"], 1.12)
        self.assertEqual(r["volatility_w_pct"], 3.40)
        self.assertEqual(r["volatility_m_pct"], 2.95)

    def test_the_outside_universe_flag_survives_loading(self):
        r = src.normalize_canonical({"ticker": "BBW", "outside_universe": True}, "x")
        self.assertTrue(r["outside_universe"])
        self.assertIsNone(src.normalize_canonical({"ticker": "A"}, "x")["outside_universe"])

    def test_ev_ebitda(self):
        self.assertEqual(ac.parse_page(_page(), "2026-10-14")[0]["ev_ebitda"], 7.42)
        neg = ac.parse_page(_page().replace("<td>7.42</td>", "<td>-3.10</td>"), "x")[0]
        self.assertEqual(neg["ev_ebitda"], -3.1)
        self.assertIsNone(src.normalize_canonical({"ticker": "ABC"}, "2026-10-05")
                          .get("ev_ebitda"))

    def test_a_snapshot_from_before_the_volatility_columns_still_loads(self):
        r = src.normalize_canonical({"ticker": "ABC", "price": 10.0}, "2026-10-05")
        self.assertIsNone(r["atr"])
        self.assertIsNone(r["volatility_w_pct"])

    def test_suffixed_sizes_become_absolute(self):
        r = ac.parse_page(_page(), "2026-10-05")[0]
        self.assertEqual(r["market_cap"], 1.03e9)
        self.assertEqual(r["avg_volume"], 330460.0)
        self.assertEqual(r["volume"], 412330.0)

    def test_plain_numbers_and_text(self):
        r = ac.parse_page(_page(), "2026-10-05")[0]
        self.assertEqual(r["pe"], 8.54)
        self.assertEqual(r["forward_pe"], 6.18)
        self.assertEqual(r["price"], 33.49)
        self.assertEqual(r["sector"], "Financial")
        self.assertEqual(r["earnings_date"], "Nov 05/a")

    def test_dashes_are_none_not_zero(self):
        html = _page().replace("<td>8.54</td>", "<td>-</td>")
        r = ac.parse_page(html, "2026-10-05")[0]
        self.assertIsNone(r["pe"])

    def test_missing_table_refuses(self):
        with self.assertRaises(ac.CaptureError):
            ac.parse_page("<html>blocked</html>", "2026-10-05")

    def test_moved_column_refuses_when_checked(self):
        bad = HEADER.replace("<th>ROE</th>", "<th>ROE (ttm)</th>")
        html = '<table class="screener_table">%s%s</table>' % (bad, _row("ABC"))
        with self.assertRaises(ac.CaptureError) as c:
            ac.parse_page(html, "2026-10-05", check=True)
        self.assertIn("column layout changed", str(c.exception))

    def test_good_header_passes_the_check(self):
        rows = ac.parse_page(_page(["ABC"]), "2026-10-05", check=True)
        self.assertEqual(len(rows), 1)


class TestSectorPartition(unittest.TestCase):
    """The partition exists because Finviz 403s past offset 1000; these pin that it holds."""

    @staticmethod
    def _names(sector, lo, hi):
        """Unique per sector: two sectors sharing a prefix must not collide on ticker."""
        i = ac.SECTORS.index(sector)
        return ["S%02dT%04d" % (i, n) for n in range(lo, hi)]

    def _fetcher(self, per_sector=60, overall=None, short=None, oversized=None):
        total = overall if overall is not None else per_sector * len(ac.SECTORS)

        def f(offset, sector=None, **kw):
            if sector is None:
                return _probe(total)
            n = oversized if (oversized and sector == "financial") else per_sector
            head = '<div>#1 / %d Total</div>' % n if offset == 1 else ""
            if short and sector == short:
                return head + _page([])
            names = self._names(sector, offset, min(offset + 20, n + 1))
            return head + _page(names)
        return f

    def test_held_names_outside_the_universe_are_fetched_and_marked(self):
        # 2026-10-19: BBW closed under $300M and fell out of the snapshot.
        asked = []

        def held_page(tickers):
            asked.append(list(tickers))
            return _page(["BBW"])
        logs = []
        blob = ac.capture("2026-10-19", fetcher=self._fetcher(), delay=0, log=logs.append,
                          held=["BBW", "GONE", self._names("energy", 1, 2)[0]],
                          ticker_fetcher=held_page)
        by = {r["ticker"]: r for r in blob["rows"]}
        self.assertEqual(asked, [["BBW", "GONE"]])          # names already in are not re-asked
        self.assertTrue(by["BBW"]["outside_universe"])
        self.assertNotIn("outside_universe", by[self._names("energy", 1, 2)[0]])
        self.assertEqual(blob["held_outside_universe"], ["BBW"])
        self.assertTrue(any("not found: GONE" in m for m in logs))

    def test_a_failed_held_fetch_does_not_fail_the_capture(self):
        def boom(tickers):
            raise ac.CaptureError("403")
        blob = ac.capture("2026-10-19", fetcher=self._fetcher(), delay=0, log=lambda m: None,
                          held=["BBW"], ticker_fetcher=boom)
        self.assertEqual(blob["held_outside_universe"], [])

    def test_every_sector_is_walked(self):
        seen = []

        def f(offset, sector=None, **kw):
            if sector is None:
                return _probe(11 * 60)
            if offset == 1:
                seen.append(sector)
            head = '<div>#1 / 60 Total</div>' if offset == 1 else ""
            return head + _page(self._names(sector, offset, min(offset + 20, 61)))
        ac.capture("2026-10-05", fetcher=f, delay=0, log=lambda *_: None)
        self.assertEqual(seen, list(ac.SECTORS))

    def test_a_sector_past_the_offset_cap_refuses(self):
        with self.assertRaises(ac.CaptureError) as c:
            ac.capture("2026-10-05", fetcher=self._fetcher(oversized=1200), delay=0,
                       log=lambda *_: None)
        self.assertIn("offset cap", str(c.exception))

    def test_a_short_sector_refuses(self):
        with self.assertRaises(ac.CaptureError) as c:
            ac.capture("2026-10-05", fetcher=self._fetcher(short="energy"), delay=0,
                       log=lambda *_: None)
        self.assertIn("energy", str(c.exception))

    def test_a_complete_capture_returns_a_blob(self):
        blob = ac.capture("2026-10-05", fetcher=self._fetcher(), delay=0,
                          log=lambda *_: None)
        self.assertEqual(blob["schema"], 3)
        self.assertEqual(blob["partition"], "sector")
        self.assertEqual(set(blob["per_sector"]), set(ac.SECTORS))
        self.assertGreaterEqual(len(blob["rows"]), 11 * 60 * 0.9)

    def test_rows_carry_the_slice_they_came_from(self):
        blob = ac.capture("2026-10-05", fetcher=self._fetcher(), delay=0,
                          log=lambda *_: None)
        self.assertIn(blob["rows"][0]["sector_slice"], ac.SECTORS)

    def test_rows_are_deduped_by_ticker(self):
        blob = ac.capture("2026-10-05", fetcher=self._fetcher(), delay=0,
                          log=lambda *_: None)
        tickers = [r["ticker"] for r in blob["rows"]]
        self.assertEqual(len(tickers), len(set(tickers)))

    def test_a_universe_far_larger_than_the_slices_refuses(self):
        """Sectors all succeed, but together they cover a fraction of the reported total."""
        with self.assertRaises(ac.CaptureError) as c:
            ac.capture("2026-10-05", fetcher=self._fetcher(per_sector=60, overall=5000),
                       delay=0, log=lambda *_: None)
        self.assertIn("missing a sector", str(c.exception))


class TestWriteAndRead(unittest.TestCase):
    def test_round_trip_through_universe_source(self):
        blob = {"schema": 3, "asof": "2026-10-05", "rows": [
            ac.parse_page(_page(["ABC"]), "2026-10-05")[0]]}
        with tempfile.TemporaryDirectory() as d:
            path = ac.write_snapshot(blob, d)
            self.assertTrue(path.endswith("universe_2026-10-05.json.gz"))
            asof, rows = src.load_local(path)
        self.assertEqual(asof, "2026-10-05")
        self.assertEqual(rows[0]["ticker"], "ABC")
        self.assertEqual(rows[0]["roe_pct"], 25.10)      # percent number, not a fraction
        self.assertEqual(rows[0]["market_cap"], 1.03e9)

    def test_legacy_snapshots_still_load_as_fractions(self):
        """The old capture.py shape must keep working; its percents are fractions."""
        legacy = {"asof": "2026-08-14", "rows": {"ABC": {"Company": "Abc", "ROE": 0.2510,
                                                         "P/E": 8.54, "Price": 33.49}}}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "universe_2026-08-14.json.gz")
            with gzip.open(p, "wt") as fh:
                json.dump(legacy, fh)
            asof, rows = src.load_local(p)
        self.assertEqual(rows[0]["roe_pct"], 25.10)

    def test_newest_local_picks_the_latest_date(self):
        with tempfile.TemporaryDirectory() as d:
            for day in ("2026-10-01", "2026-10-05", "2026-09-30"):
                ac.write_snapshot({"schema": 3, "asof": day, "rows": []}, d)
            self.assertTrue(src.newest_local(d).endswith("universe_2026-10-05.json.gz"))

    def test_newest_local_on_an_empty_dir(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(src.newest_local(d))


class TestCapturedAfterClose(unittest.TestCase):
    """A file named for today is only today's capture if it was taken after the close."""

    def _snap(self, captured_at):
        d = tempfile.mkdtemp()
        return ac.write_snapshot({"schema": 3, "asof": "2026-10-05",
                                  "captured_at": captured_at, "rows": []}, d)

    def test_a_pre_open_capture_does_not_count(self):
        """The 08:53 ET capture that held Friday's prices on 2026-10-05."""
        self.assertFalse(ac.captured_after_close(self._snap("2026-10-05T12:53:45+00:00"),
                                                 "2026-10-05"))

    def test_an_after_close_capture_counts(self):
        self.assertTrue(ac.captured_after_close(self._snap("2026-10-05T20:46:00+00:00"),
                                                "2026-10-05"))

    def test_the_close_itself_counts(self):
        self.assertTrue(ac.captured_after_close(self._snap("2026-10-05T20:00:00+00:00"),
                                                "2026-10-05"))

    def test_standard_time_is_handled(self):
        """In December the close is 21:00 UTC, not 20:00; 20:30 UTC is still mid-session."""
        d = tempfile.mkdtemp()
        p = ac.write_snapshot({"schema": 3, "asof": "2026-12-07",
                               "captured_at": "2026-12-07T20:30:00+00:00", "rows": []}, d)
        self.assertFalse(ac.captured_after_close(p, "2026-12-07"))

    def test_an_undated_file_does_not_count(self):
        d = tempfile.mkdtemp()
        p = ac.write_snapshot({"schema": 3, "asof": "2026-10-05", "rows": []}, d)
        self.assertFalse(ac.captured_after_close(p, "2026-10-05"))


def _json_page(rows, total=None):
    import json as _j
    d = {"url": "/screener/stocks", "data": {"rows": rows, "totalCount": total or len(rows),
                                            "firstRow": 0, "pageSize": 20}}
    return ('<html><script type="application/json" data-ssr-props="ssr-island-1">%s</script>'
            '</html>' % _j.dumps(d))


def _json_row(ticker="APA", **nums):
    n = {"marketCap": 17433.4, "PE": 10.52, "forwardPE": 9.81, "evEbitda": 3.59, "roe": 25.95,
         "roi": 15.58, "debtEq": 0.55, "netMargin": 19.04, "sma200": 36.1, "price": 49.76,
         "averageVolume": 5543339.0, "change": 1.24, "dividendYield": 2.02,
         "volatility1w": 2.58, "volatility4w": 3.01, "averageTrueRange": 1.5}
    n.update(nums)
    return {"text": {"ticker": ticker, "company": "APA Corp", "sector": "Energy",
                     "industry": "Oil & Gas E&P", "country": "USA",
                     "earningsDate": "2026-11-05T08:30:00"}, "numbers": n}


class TestJsonPage(unittest.TestCase):
    """2026-10-19: Finviz moved the rows into embedded JSON."""

    def test_fields_and_units(self):
        r = ac.parse_page(_json_page([_json_row()]), "2026-10-19", check=True)[0]
        self.assertEqual(r["ticker"], "APA")
        self.assertAlmostEqual(r["market_cap"], 17433.4e6)        # millions -> absolute
        self.assertEqual((r["pe"], r["roic_pct"], r["profit_margin_pct"]), (10.52, 15.58, 19.04))
        self.assertEqual((r["volatility_w_pct"], r["volatility_m_pct"], r["atr"]),
                         (2.58, 3.01, 1.5))
        self.assertEqual(r["ev_ebitda"], 3.59)
        self.assertEqual(r["earnings_date"], "Nov 05/b")

    def test_after_close_earnings_and_missing_values(self):
        row = _json_row("LOSS")
        del row["numbers"]["PE"]
        row["text"]["earningsDate"] = "2026-10-28T16:30:00"
        r = ac.parse_page(_json_page([_json_row(), row]), "x", check=True)[1]
        self.assertIsNone(r["pe"])                                  # omitted, not zero
        self.assertEqual(r["earnings_date"], "Oct 28/a")

    def test_a_field_no_row_carries_refuses(self):
        rows = [_json_row("A"), _json_row("B")]
        for r in rows:
            del r["numbers"]["roi"]
        with self.assertRaises(ac.CaptureError):
            ac.parse_page(_json_page(rows), "x", check=True)

    def test_totals_come_from_the_json(self):
        self.assertEqual(ac.parse_total_in_sector(_json_page([_json_row()], 186), "energy"), 186)
        self.assertEqual(ac.parse_total(_json_page([_json_row()], 3376)), 3376)


if __name__ == "__main__":
    unittest.main()
