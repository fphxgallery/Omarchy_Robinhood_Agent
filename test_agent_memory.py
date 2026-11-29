#!/usr/bin/env python3
"""Tests for agent_memory: ticker history, the watch scorecard, and the monthly digest."""

import unittest

import agent_memory as am


def _note(date, watch=(), obs=(), rules=()):
    return {"date": date, "headline": "H %s" % date,
            "watch": [{"ticker": t, "why": w} for t, w in watch],
            "observations": [{"kind": "risk", "text": x} for x in obs],
            "rule_suggestions": [{"rule": r, "evidence": "e"} for r in rules]}


class FakePrices(am.Prices):
    def __init__(self, table):
        self.dates = sorted(table)
        self.paths = {d: d for d in self.dates}
        self._cache = dict(table)


class TestTickerHistory(unittest.TestCase):
    def test_newest_first_word_match_and_today_excluded(self):
        past = [_note("2026-10-01", obs=["KSPI fell 4%", "SKSPI is a different name"]),
                _note("2026-10-02", watch=[("KSPI", "largest loss")]),
                _note("2026-10-03", obs=["KSPI again"])]
        h = am.ticker_history(past, ["KSPI", "TNK"], "2026-10-03")
        self.assertEqual([x["date"] for x in h["KSPI"]], ["2026-10-02", "2026-10-01"])
        self.assertEqual(h["KSPI"][0]["kind"], "watch")
        self.assertEqual(len(h["KSPI"]), 2)                      # SKSPI is not KSPI
        self.assertNotIn("TNK", h)


class TestScorecard(unittest.TestCase):
    def test_changes_after_and_fills_since(self):
        table = {"2026-10-%02d" % d: {"APAM": 10.0 + d} for d in range(1, 26)}
        past = [_note("2026-10-01", watch=[("APAM", "near 52w low")])]
        fills = [{"symbol": "APAM", "state": "filled", "side": "buy", "cumulative_quantity": "2",
                  "average_price": "12", "created_at": "2026-10-03T15:00:00Z",
                  "placed_agent": "agentic"},
                 {"symbol": "APAM", "state": "filled", "side": "buy",
                  "created_at": "2026-09-20T15:00:00Z"}]
        s = am.watch_scorecard(past, "2026-10-25", FakePrices(table), fills)
        row = s["items"][0]
        self.assertEqual(row["price_then"], 11.0)
        self.assertEqual(row["change_5_snapshots_pct"], 45.5)    # 16 / 11
        self.assertEqual(row["change_20_snapshots_pct"], 181.8)  # 31 / 11
        self.assertEqual([f["date"] for f in row["fills_since"]], ["2026-10-03"])
        self.assertEqual(s["summary"]["after_5_snapshots"]["rose"], 1)

    def test_too_recent_to_score(self):
        table = {"2026-10-01": {"X": 1.0}, "2026-10-02": {"X": 2.0}}
        s = am.watch_scorecard([_note("2026-10-01", watch=[("X", "w")])], "2026-10-02",
                               FakePrices(table), [])
        self.assertNotIn("change_5_snapshots_pct", s["items"][0])
        self.assertEqual(s["summary"], {})


class TestDigest(unittest.TestCase):
    def test_only_notes_older_than_the_recent_window(self):
        past = [_note("2026-09-%02d" % d, watch=[("KSPI", "w")], rules=["caps"])
                for d in range(1, 13)]
        d = am.digest(past, "2026-10-01", recent=10)
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["notes"], 2)
        self.assertEqual(d[0]["watched"], {"KSPI": 2})
        self.assertEqual(d[0]["suggested_rules"], ["caps"])
        self.assertEqual(am.digest(past[:5], "2026-10-01", recent=10), [])


if __name__ == "__main__":
    unittest.main()
