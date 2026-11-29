#!/usr/bin/env python3
"""Tests for agent_analyst_page: one page per note, navigation, and suggestion status."""

import json
import os
import tempfile
import unittest

import agent_analyst_page as ap


def _note(date, kind="daily", rule="max_orders_per_run"):
    return {"date": date, "kind": kind, "model": "claude-opus-5-5",
            "headline": "Headline <%s>" % date,
            "observations": [{"kind": "risk", "text": "Cash is 62%"}],
            "watch": [{"ticker": "KSPI", "why": "largest loss"}],
            "questions": ["Was it a deposit?"],
            "rule_suggestions": [{"rule": rule, "change": "c", "evidence": "e", "test": "t",
                                  "confidence": "medium"}]}


def _runs(*notes, decisions=None):
    d = tempfile.mkdtemp()
    for n in notes:
        os.makedirs(os.path.join(d, n["date"]))
        with open(os.path.join(d, n["date"], "analyst_%s.json" % n["date"]), "w") as fh:
            json.dump(n, fh)
    if decisions is not None:
        with open(os.path.join(d, ap.DECISIONS), "w") as fh:
            json.dump(decisions, fh)
    return d


class TestPages(unittest.TestCase):
    def test_one_page_per_note_with_prev_and_next(self):
        d = _runs(_note("2026-10-07"), _note("2026-10-08"), _note("2026-10-09", "weekly"))
        written = ap.write_pages(d, os.path.join(d, "web"))
        self.assertEqual([os.path.basename(p) for p in written],
                         ["2026-10-07.html", "2026-10-08.html", "2026-10-09.html"])
        mid = open(written[1]).read()
        self.assertIn('<a href="2026-10-07.html">‹ Oct 7</a>', mid)
        self.assertIn('<a href="2026-10-09.html">Oct 9 ›</a>', mid)
        self.assertIn('<a href="../index.html">← Report</a>', mid)
        self.assertIn("Headline &lt;2026-10-08&gt;", mid)            # escaped
        self.assertIn('<span class="pill weekly">weekly</span>', mid)  # archive marks Friday
        self.assertIn('href="../trades.html"', mid)                    # shared sidebar
        self.assertTrue(os.path.exists(os.path.join(d, "web", "analyst", "latest.html")))

    def test_earlier_notes_capped_with_an_all_notes_page(self):
        d = _runs(*[_note("2026-09-%02d" % i) for i in range(16, 30)])    # 14 notes
        pages = ap.write_pages(d, os.path.join(d, "web"))
        last = open(pages[-1]).read()
        self.assertIn("<span>10 of 14</span>", last)
        self.assertIn('<a href="all.html">All 14 notes →</a>', last)
        self.assertNotIn('<a href="2026-09-19.html">', last)        # 11th newest is off the card
        every = open(os.path.join(d, "web", "analyst", "all.html")).read()
        self.assertIn("September 2026", every)
        self.assertEqual(every.count('<div class="row">'), 14)

    def test_suggestion_status_comes_from_decisions(self):
        d = _runs(_note("2026-10-07"), _note("2026-10-08"),
                  decisions=[{"date": "2026-10-07", "rule": "max_orders_per_run",
                              "status": "adopted", "decided_on": "2026-10-07",
                              "note": "exits off the buy cap"}])
        pages = ap.write_pages(d, os.path.join(d, "web"))
        first, second = open(pages[0]).read(), open(pages[1]).read()
        self.assertIn('<span class="pill adopted">Adopted Oct 7</span>', first)
        self.assertIn("exits off the buy cap", first)
        # The same rule suggested again on a later day is a new, open suggestion.
        self.assertIn('<span class="pill open">Open</span>', second)

    def test_a_tested_suggestion_shows_its_retest_date(self):
        d = _runs(_note("2026-10-09", rule="caps"),
                  decisions=[{"date": "2026-10-09", "rule": "caps", "status": "tested",
                              "decided_on": "2026-10-09", "retest": "2026-11-08",
                              "note": "replay: no edge"}])
        page = open(ap.write_pages(d, os.path.join(d, "web"))[0]).read()
        self.assertIn('<span class="pill tested">Tested Oct 9 · retest Nov 8</span>', page)
        self.assertIn("replay: no edge", page)

    def test_questions_tagged_and_bugs_first(self):
        n = _note("2026-11-25")
        n["questions"] = [{"text": "Has Hafnia set a record date?", "kind": "outside fact"},
                          {"text": "Why did YALA wait with no room?", "kind": "possible bug"}]
        page = open(ap.write_pages(_runs(n), tempfile.mkdtemp())[0]).read()
        self.assertIn('<span class="pill down">possible bug</span> Why did YALA', page)
        self.assertIn('<span class="pill accent">outside fact</span> Has Hafnia', page)
        self.assertLess(page.index("Why did YALA"), page.index("Has Hafnia"))

    def test_older_plain_string_questions_show_untagged(self):
        page = open(ap.write_pages(_runs(_note("2026-10-07")), tempfile.mkdtemp())[0]).read()
        self.assertIn('<div class="row">Was it a deposit?</div>', page)

    def test_no_notes_no_pages_and_no_crash(self):
        d = tempfile.mkdtemp()
        self.assertEqual(ap.write_pages(d, os.path.join(d, "web")), [])

    def test_no_external_resources(self):
        page = ap.render_note(_note("2026-10-07"), [])
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertNotIn("<script src", page)


class TestObservationText(unittest.TestCase):
    TEXT = ("**Exits and checks**\n- **DDI:** exit at 16.01, about +$90.\n"
            "  - BVN fell -6.9% (ROE 9.0)\n- Plain line with DDI2 and 11-10.")

    def test_title_bullets_and_nesting(self):
        title, body = ap.observation_html(self.TEXT, ap._ticker_re({"DDI", "BVN"}))
        self.assertEqual(title, "Exits and checks")
        self.assertEqual(body.count("<ul>"), 2)
        self.assertTrue(body.startswith("<ul><li><b>"))
        self.assertTrue(body.endswith("</li></ul>"))

    def test_tickers_linked_and_signed_figures_coloured(self):
        _, body = ap.observation_html(self.TEXT, ap._ticker_re({"DDI", "BVN"}))
        self.assertIn('<a class="t" href="../stock/DDI.html">DDI</a>', body)
        self.assertIn('href="../stock/BVN.html"', body)
        self.assertNotIn("DDI2</a>", body)                      # whole tickers only
        self.assertIn('<span class="n pos">+$90</span>', body)
        self.assertIn('<span class="n neg">-6.9%</span>', body)
        self.assertNotIn('n neg">-10', body)                    # a date is not a figure
        self.assertNotIn("**", body)

    def test_no_title_and_no_tickers(self):
        title, body = ap.observation_html("Just a sentence with <b>.", None)
        self.assertEqual(title, "")
        self.assertEqual(body, "<p>Just a sentence with &lt;b&gt;.</p>")


if __name__ == "__main__":
    unittest.main()
