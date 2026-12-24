#!/usr/bin/env python3
"""Where the gap to SPY and IWN came from: each holding's share of the book's return.

Built 2026-12-23. The Performance chart says how far behind or ahead the book is; this says
why. Between two runs every name's dollar result is exact:

    pnl = value at the later run - value at the earlier one + sale proceeds - purchase cost

and its share of the book's return is pnl / account value at the earlier run, scaled by the
book's chained index so the shares add up to the same time-weighted return the chart shows.

Against a benchmark, a name is credited with what it made beyond what the same dollars would
have made in the benchmark: pnl - exposure x benchmark return, where exposure is its value
at the earlier run (or what was paid, for a name bought in between). Cash that sat idle is
charged the benchmark's return on its own row, and dividends and interest (the history's
income) get theirs. What is left goes on a "price timing" row: the positions are priced from
the Finviz snapshot and the account value from the broker, which differ by a few tens of
dollars on any day and mostly cancel. With it every column adds up to the gap on the chart.

Plans before the first run directory (the reconstructed September rows) have no positions
block, so the breakdown starts at the first day with a plan. Report only: nothing here feeds
a decision.
"""
import argparse
import glob
import html
import json
import os
import sys

BENCHMARKS = ("SPY", "IWN")
DEFAULT_RUNS = os.path.expanduser("~/stock_agent_runs")


def _load(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_plans(runs_dir: str) -> dict:
    """{day: plan} for every run directory whose plan has a positions block."""
    out = {}
    for p in glob.glob(os.path.join(runs_dir, "20*", "plan_20*.json")):
        plan = _load(p)
        day = (plan or {}).get("generated_for")
        if day and plan.get("positions") is not None and os.path.basename(os.path.dirname(p)) == day:
            out[day] = plan
    return out


def load_fills(runs_dir: str) -> list:
    """Every filled order the runs have seen, once each (the trade ledger, then fill files)."""
    seen = {}
    ledger = _load(os.path.join(runs_dir, "fills_ledger.json")) or {}
    for o in (ledger.values() if isinstance(ledger, dict) else ledger):
        if o.get("id"):
            seen[o["id"]] = o
    for p in glob.glob(os.path.join(runs_dir, "20*", "fills_20*.json")):
        d = _load(p) or {}
        for o in (d.get("data") or d).get("orders") or []:
            if o.get("id"):
                seen.setdefault(o["id"], o)
    return [o for o in seen.values() if o.get("state", "filled") == "filled"]


def _trades(fills: list, lo: str, hi: str) -> dict:
    """{ticker: (bought $, sold $)} for fills after `lo` up to and including `hi`."""
    out = {}
    for o in fills:
        day = (o.get("last_transaction_at") or o.get("created_at") or "")[:10]
        if not (lo < day <= hi) or not o.get("symbol"):
            continue
        try:
            amt = float(o.get("cumulative_quantity") or 0) * float(o.get("average_price") or 0)
        except (TypeError, ValueError):
            continue
        b, s = out.get(o["symbol"], (0.0, 0.0))
        out[o["symbol"]] = (b + amt, s) if o.get("side") == "buy" else (b, s + amt)
    return out


def _values(plan: dict) -> dict:
    return {b["ticker"]: b["shares"] * b["price"] for b in plan.get("positions") or []
            if b.get("ticker") and b.get("price") is not None}


def _filled_values(plans: dict, days: list, fills: list) -> dict:
    """{day: {ticker: value}}, with a held name's missing days filled in.

    Two early plans lost a held name for a day (BBW had no price on 2026-10-19, VISN was
    left out on 2026-11-06). Read as zero, that is a total loss and then a free purchase. So
    a name that is missing and priced again later keeps its last value, moved by its fills;
    one that never comes back, or was sold in between, is taken as gone.
    """
    out = {d: _values(plans[d]) for d in days}
    for i, d in enumerate(days[1:], 1):
        trades = _trades(fills, days[i - 1], d)
        for t, last in out[days[i - 1]].items():
            if t in out[d] or trades.get(t, (0.0, 0.0))[1]:
                continue
            back = next((x for x in days[i + 1:] if t in out[x]), None)
            if back:
                out[d][t] = last + trades.get(t, (0.0, 0.0))[0]
    return out


def breakdown(plans: dict, history: list, fills: list, countries: dict = None) -> dict:
    """The book's return since the first plan, split by name, plus each name's part of the
    gap to each benchmark. {} until two days have both a plan and benchmark closes."""
    countries = countries or {}
    hist = {r["date"]: r for r in history if r.get("date") and r.get("account_value")
            and all((r.get("bench") or {}).get(b) for b in BENCHMARKS)}
    days = sorted(d for d in plans if d in hist)
    if len(days) < 2:
        return {}
    sector = {}
    for d in days:
        for b in plans[d].get("positions") or []:
            if b.get("ticker") and b.get("sector"):
                sector[b["ticker"]] = b["sector"]
    rows, cash_vs, index, income = {}, {b: 0.0 for b in BENCHMARKS}, 1.0, 0.0
    values = _filled_values(plans, days, fills)
    for d0, d1 in zip(days, days[1:]):
        h0, h1 = hist[d0], hist[d1]
        a0 = h0["account_value"]
        v0, v1 = values[d0], values[d1]
        trades = _trades(fills, d0, d1)
        rb = {b: h1["bench"][b] / h0["bench"][b] - 1.0 for b in BENCHMARKS}
        exposed = 0.0
        for t in set(v0) | set(v1) | set(trades):
            bought, sold = trades.get(t, (0.0, 0.0))
            pnl = v1.get(t, 0.0) - v0.get(t, 0.0) + sold - bought
            exposure = v0.get(t, 0.0) or bought
            exposed += exposure
            r = rows.setdefault(t, {"ticker": t, "pts": 0.0, "vs": {b: 0.0 for b in BENCHMARKS}})
            r["pts"] += index * pnl / a0 * 100.0
            for b in BENCHMARKS:
                r["vs"][b] += index * (pnl - exposure * rb[b]) / a0 * 100.0
        for b in BENCHMARKS:
            cash_vs[b] += index * -(a0 - exposed) * rb[b] / a0 * 100.0
        income += index * (h1.get("income") or 0.0) / a0 * 100.0
        index *= (h1["account_value"] - (h1.get("flow") or 0.0)) / a0
    book = (index - 1.0) * 100.0
    bench = {b: (hist[days[-1]]["bench"][b] / hist[days[0]]["bench"][b] - 1.0) * 100.0
             for b in BENCHMARKS}
    named = sum(r["pts"] for r in rows.values())
    out_rows = []
    for t, r in rows.items():
        if abs(r["pts"]) < 0.005 and all(abs(v) < 0.005 for v in r["vs"].values()):
            continue
        out_rows.append({"ticker": t, "sector": sector.get(t) or "Unknown",
                         "country": countries.get(t) or "Unknown",
                         "pts": round(r["pts"], 2),
                         "vs": {b: round(v, 2) for b, v in r["vs"].items()}})
    out_rows.sort(key=lambda r: r["vs"]["SPY"])
    other_vs = {b: (book - bench[b]) - sum(r["vs"][b] for r in rows.values()) - cash_vs[b]
                - income for b in BENCHMARKS}
    return {"start": days[0], "end": days[-1], "days": len(days),
            "book_pct": round(book, 2), "bench_pct": {b: round(v, 2) for b, v in bench.items()},
            "rows": out_rows,
            "cash": {b: round(v, 2) for b, v in cash_vs.items()},
            "income": round(income, 2),
            "other": {"pts": round(book - named - income, 2),
                      "vs": {b: round(v, 2) for b, v in other_vs.items()}}}


def group(result: dict, key: str) -> list:
    """Rows summed by `key` ("sector" or "country"), worst against SPY first."""
    out = {}
    for r in result.get("rows") or []:
        g = out.setdefault(r[key], {key: r[key], "names": 0, "pts": 0.0,
                                    "vs": {b: 0.0 for b in BENCHMARKS}})
        g["names"] += 1
        g["pts"] += r["pts"]
        for b in BENCHMARKS:
            g["vs"][b] += r["vs"][b]
    rows = list(out.values())
    for g in rows:
        g["pts"] = round(g["pts"], 2)
        g["vs"] = {b: round(v, 2) for b, v in g["vs"].items()}
    return sorted(rows, key=lambda g: g["vs"]["SPY"])


def countries_from(snapshot_dir: str) -> dict:
    """{ticker: country} from the newest universe snapshot; {} if there is none."""
    paths = sorted(glob.glob(os.path.join(snapshot_dir, "universe_*.json.gz")))
    if not paths:
        return {}
    try:
        import universe_source
        _asof, rows = universe_source.load_local(paths[-1])
    except Exception:                       # noqa: BLE001 -- countries are a nicety
        return {}
    return {r["ticker"]: r.get("country") for r in rows if r.get("ticker")}


def compute(runs_dir: str, snapshot_dir: str, history: list = None) -> dict:
    if history is None:
        history = []
        try:
            with open(os.path.join(runs_dir, "history.jsonl")) as fh:
                for line in fh:
                    try:
                        history.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
    return breakdown(load_plans(runs_dir), history, load_fills(runs_dir),
                     countries_from(snapshot_dir))


def brief(result: dict, top: int = 5) -> dict:
    """The compact form for the analyst's briefing."""
    if not result:
        return {}
    rows = result["rows"]
    return {"start": result["start"], "end": result["end"], "book_pct": result["book_pct"],
            "bench_pct": result["bench_pct"], "idle_cash_vs": result["cash"],
            "dividends_interest_pts": result["income"],
            "other_vs": result["other"]["vs"],
            "by_sector": [{"sector": g["sector"], "names": g["names"], "pts": g["pts"],
                           "vs": g["vs"]} for g in group(result, "sector")],
            "by_country": [{"country": g["country"], "names": g["names"], "pts": g["pts"],
                            "vs": g["vs"]} for g in group(result, "country")],
            "worst_vs_spy": rows[:top], "best_vs_spy": rows[::-1][:top]}


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _pct(v, d=2) -> str:
    return "%s%s%%" % ("+" if v > 0 else "\u2212" if v < 0 else "", ("{:.%df}" % d).format(abs(v)))


GAP_STYLE = """<style>
.gapc{margin-top:12px}.gap3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px}
.gap3 table{width:100%;border-collapse:collapse;font-size:12px}
.gap3 th{font-weight:400;color:var(--dim);text-align:right;padding:3px 4px}
.gap3 td{padding:4px;border-top:1px solid var(--line);text-align:right;white-space:nowrap}
.gap3 th.l,.gap3 td.l{text-align:left;overflow:hidden;text-overflow:ellipsis;max-width:0;width:50%}
.gap3 tr.x td{color:var(--dim)}.gap3 tr.t td{font-weight:500;border-top:1px solid var(--dim)}
@media (max-width:980px){.gap3{grid-template-columns:minmax(0,1fr)}}
</style>"""


def card_html(gap: dict) -> str:
    """The Lab page's card. Each column adds up to the book's return minus the benchmark's
    over the same days."""
    if not gap:
        return ""

    def num(v):
        return '<span class="%s">%+.2f</span>' % ("pos" if v > 0 else "neg" if v < 0 else "", v)

    def table(title, rows, extra=True):
        head = ('<tr><th class="l">%s</th><th>pts</th><th>vs SPY</th><th>vs IWN</th></tr>'
                % title)
        body = "".join('<tr><td class="l">%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
                       % (lab, num(p), num(v["SPY"]), num(v["IWN"])) for lab, p, v in rows)
        if extra:
            body += ('<tr class="x"><td class="l">idle cash</td><td></td><td>%s</td><td>%s</td></tr>'
                     % (num(gap["cash"]["SPY"]), num(gap["cash"]["IWN"])))
            body += ('<tr class="x"><td class="l">dividends, interest</td><td>%s</td><td>%s</td>'
                     '<td>%s</td></tr>' % (num(gap["income"]), num(gap["income"]),
                                           num(gap["income"])))
            body += ('<tr class="x"><td class="l">price timing</td><td>%s</td><td>%s</td>'
                     '<td>%s</td></tr>' % (num(gap["other"]["pts"]), num(gap["other"]["vs"]["SPY"]),
                                           num(gap["other"]["vs"]["IWN"])))
            b, bp = gap["book_pct"], gap["bench_pct"]
            body += ('<tr class="t"><td class="l">total</td><td>%s</td><td>%s</td><td>%s</td></tr>'
                     % (num(b), num(b - bp["SPY"]), num(b - bp["IWN"])))
        return "<table>%s%s</table>" % (head, body)

    def grouped(key):
        return [("%s (%d)" % (_e(g[key]), g["names"]), g["pts"], g["vs"])
                for g in group(gap, key)]
    rows = gap["rows"]
    names = rows[:6] + [r for r in rows[::-1][:6] if r not in rows[:6]][::-1]
    names = [('<a href="stock/%s.html">%s</a> <span class="muted">%s</span>'
              % (_e(r["ticker"]), _e(r["ticker"]), _e(r["sector"])), r["pts"], r["vs"])
             for r in names]
    return (GAP_STYLE + '<div class="card gapc"><h3>Where the gap came from<span>%s → %s · book '
            '%s · SPY %s · IWN %s</span></h3><div class="gap3">%s%s%s</div>'
            '<p class="muted small">Each name\'s points are its share of the book\'s return; '
            '"vs" is what it made beyond the same dollars in the benchmark. Idle cash is charged '
            'the benchmark\'s return. Columns add up to the gap over these dates, which start at '
            'the first saved plan, so they can differ from the chart\'s range. Names: the six '
            'worst and six best against SPY.</p></div>'
            % (_e(gap["start"]), _e(gap["end"]), _pct(gap["book_pct"], 2),
               _pct(gap["bench_pct"]["SPY"], 2), _pct(gap["bench_pct"]["IWN"], 2),
               table("Sector", grouped("sector")), table("Country", grouped("country")),
               table("Name", names, extra=False)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Where the gap to SPY and IWN came from.")
    ap.add_argument("--runs-dir", default=DEFAULT_RUNS)
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    a = ap.parse_args(argv)
    r = compute(a.runs_dir, a.snapshot_dir)
    if not r:
        print("gap: fewer than two days with a plan and benchmark closes")
        return 0
    print("%s -> %s: book %+.2f%%, SPY %+.2f%%, IWN %+.2f%%"
          % (r["start"], r["end"], r["book_pct"], r["bench_pct"]["SPY"], r["bench_pct"]["IWN"]))
    for key in ("sector", "country"):
        print("\nby %s%s" % (key, " " * 18 + "pts   vs SPY  vs IWN"))
        for g in group(r, key):
            print("  %-26s %6.2f  %6.2f  %6.2f" % ("%s (%d)" % (g[key], g["names"]), g["pts"],
                                                  g["vs"]["SPY"], g["vs"]["IWN"]))
    print("  %-26s %6s  %6.2f  %6.2f" % ("idle cash", "", r["cash"]["SPY"], r["cash"]["IWN"]))
    print("  %-26s %6.2f  %6.2f  %6.2f" % ("dividends, interest", r["income"], r["income"],
                                          r["income"]))
    print("  %-26s %6.2f  %6.2f  %6.2f" % ("price timing", r["other"]["pts"], r["other"]["vs"]["SPY"],
                                          r["other"]["vs"]["IWN"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
