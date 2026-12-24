import json
import os
import tempfile
import unittest

import agent_gap as ag
import agent_web as aw


def plan(day, account, cash, positions):
    return {"generated_for": day, "account_value": account, "cash": cash,
            "positions": [dict({"sector": "Energy"}, ticker=t, shares=s, price=p)
                          for t, s, p in positions]}


def hist(day, account, spy, iwn, flow=0.0, income=0.0):
    return {"date": day, "account_value": account, "flow": flow, "income": income,
            "bench": {"SPY": spy, "IWN": iwn}}


def fill(day, sym, side, qty, price, oid):
    return {"id": oid, "symbol": sym, "side": side, "state": "filled",
            "cumulative_quantity": str(qty), "average_price": str(price),
            "last_transaction_at": day + "T15:00:00Z"}


class TestBreakdown(unittest.TestCase):
    def setUp(self):
        # Day 1: A 10 @ 50 (500), cash 500, account 1000.
        # Day 2: A at 55 (+50); B bought 5 @ 20 (100), closes at 22 (+10); account 1060.
        # Day 3: A sold 10 @ 50 (-50 on the day); B at 24 (+10); account 1020.
        self.plans = {
            "2026-10-01": plan("2026-10-01", 1000.0, 500.0, [("A", 10, 50.0)]),
            "2026-10-02": plan("2026-10-02", 1060.0, 400.0, [("A", 10, 55.0), ("B", 5, 22.0)]),
            "2026-10-03": plan("2026-10-03", 1020.0, 900.0, [("B", 5, 24.0)]),
        }
        self.plans["2026-10-02"]["positions"][1]["sector"] = "Technology"
        self.plans["2026-10-03"]["positions"][0]["sector"] = "Technology"
        self.history = [hist("2026-10-01", 1000.0, 100.0, 50.0),
                        hist("2026-10-02", 1060.0, 102.0, 50.0),
                        hist("2026-10-03", 1020.0, 102.0, 51.0)]
        self.fills = [fill("2026-10-02", "B", "buy", 5, 20.0, "o1"),
                      fill("2026-10-03", "A", "sell", 10, 50.0, "o2")]

    def test_names_add_up_to_the_book_and_gaps(self):
        r = ag.breakdown(self.plans, self.history, self.fills, {"A": "USA"})
        self.assertEqual((r["start"], r["end"], r["days"]), ("2026-10-01", "2026-10-03", 3))
        self.assertAlmostEqual(r["book_pct"], 2.0)
        self.assertEqual(r["bench_pct"], {"SPY": 2.0, "IWN": 2.0})
        by = {x["ticker"]: x for x in r["rows"]}
        # A: +50 on 1000 (5 pts), then -50 on 1060 scaled by 1.06 (-5 pts) -> 0
        self.assertAlmostEqual(by["A"]["pts"], 0.0, places=2)
        # B: +10 on 1000 (1 pt), +10 on 1060 x 1.06 (1 pt) -> 2
        self.assertAlmostEqual(by["B"]["pts"], 2.0, places=2)
        self.assertEqual((by["A"]["country"], by["B"]["country"]), ("USA", "Unknown"))
        self.assertEqual(by["B"]["sector"], "Technology")
        for b in ("SPY", "IWN"):
            total = sum(x["vs"][b] for x in r["rows"]) + r["cash"][b] + r["income"] \
                + r["other"]["vs"][b]
            self.assertAlmostEqual(total, r["book_pct"] - r["bench_pct"][b], places=1)
        # Day 2 SPY +2%: A's 500 exposure owed 10, made 50 -> +4 pts vs SPY that day.
        self.assertAlmostEqual(r["other"]["pts"], 0.0, places=2)

    def test_income_gets_its_own_line(self):
        self.history[2] = hist("2026-10-03", 1030.0, 102.0, 51.0, income=10.0)
        r = ag.breakdown(self.plans, self.history, self.fills)
        self.assertAlmostEqual(r["income"], 10.0 / 1060.0 * 1.06 * 100, places=2)
        self.assertAlmostEqual(r["other"]["pts"], 0.0, places=2)

    def test_needs_two_days_with_plan_and_closes(self):
        self.assertEqual(ag.breakdown({"2026-10-01": self.plans["2026-10-01"]},
                                      self.history, []), {})
        no_bench = [dict(h, bench={}) for h in self.history]
        self.assertEqual(ag.breakdown(self.plans, no_bench, []), {})

    def test_a_held_name_missing_for_a_day_is_not_a_loss(self):
        for hole in ([("A", 10, None)], []):          # no price that day, or left out
            plans = {"2026-10-01": plan("2026-10-01", 1000.0, 500.0, [("A", 10, 50.0)]),
                     "2026-10-02": plan("2026-10-02", 1000.0, 500.0, hole),
                     "2026-10-03": plan("2026-10-03", 1050.0, 500.0, [("A", 10, 55.0)])}
            history = [hist("2026-10-01", 1000.0, 100.0, 50.0),
                       hist("2026-10-02", 1000.0, 110.0, 50.0),
                       hist("2026-10-03", 1050.0, 110.0, 50.0)]
            r = ag.breakdown(plans, history, [])
            self.assertAlmostEqual(r["rows"][0]["pts"], 5.0)
            self.assertAlmostEqual(r["rows"][0]["vs"]["SPY"], 0.0)   # owed 5 on day 2
            self.assertAlmostEqual(r["other"]["pts"], 0.0)

    def test_a_name_sold_then_rebought_is_not_carried(self):
        self.plans["2026-10-04"] = plan("2026-10-04", 1020.0, 370.0,
                                        [("A", 10, 53.0), ("B", 5, 24.0)])
        self.history.append(hist("2026-10-04", 1020.0, 102.0, 51.0))
        self.fills.append(fill("2026-10-04", "A", "buy", 10, 53.0, "o3"))
        r = ag.breakdown(self.plans, self.history, self.fills)
        self.assertAlmostEqual({x["ticker"]: x for x in r["rows"]}["B"]["pts"], 2.0, places=2)
        self.assertNotIn("A", {x["ticker"] for x in r["rows"] if abs(x["pts"]) > 0.01})

    def test_group_and_brief(self):
        r = ag.breakdown(self.plans, self.history, self.fills)
        groups = ag.group(r, "sector")
        self.assertEqual({g["sector"] for g in groups}, {"Energy", "Technology"})
        b = ag.brief(r)
        self.assertEqual(b["book_pct"], r["book_pct"])
        self.assertIn("by_country", b)
        self.assertEqual(ag.brief({}), {})


class TestFilesAndCard(unittest.TestCase):
    def test_compute_reads_runs_and_card_renders(self):
        with tempfile.TemporaryDirectory() as d:
            for day, acct, pos in (("2026-10-01", 1000.0, [("A", 10, 50.0)]),
                                   ("2026-10-02", 1050.0, [("A", 10, 55.0)])):
                os.makedirs(os.path.join(d, day))
                with open(os.path.join(d, day, "plan_%s.json" % day), "w") as fh:
                    json.dump(plan(day, acct, 500.0, pos), fh)
            with open(os.path.join(d, "history.jsonl"), "w") as fh:
                fh.write(json.dumps(hist("2026-10-01", 1000.0, 100.0, 50.0)) + "\n")
                fh.write("not json\n")
                fh.write(json.dumps(hist("2026-10-02", 1050.0, 101.0, 49.0)) + "\n")
            r = ag.compute(d, os.path.join(d, "no-snapshots"))
            self.assertAlmostEqual(r["book_pct"], 5.0)
            html = ag.card_html(r)
            self.assertIn("Where the gap came from", html)
            self.assertIn('href="stock/A.html"', html)
            self.assertIn("idle cash", html)
            self.assertEqual(ag.card_html({}), "")
            aw._save_gap(d, r)
            aw._save_gap(d, {})                    # a failure keeps the last good one
            os.makedirs(os.path.join(d, "lab"))
            import agent_lab
            page = agent_lab.render(os.path.join(d, "lab"))
            self.assertIn("Where the gap came from", page)
            self.assertNotIn("Where the gap", aw.render(plan("2026-10-02", 1050.0, 500.0,
                                                             [("A", 10, 55.0)]), [], []))
            self.assertEqual(aw._gap(os.path.join(d, "missing"), d, []), {})


if __name__ == "__main__":
    unittest.main()
