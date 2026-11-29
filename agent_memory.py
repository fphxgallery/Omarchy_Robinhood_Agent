#!/usr/bin/env python3
"""The analyst's longer memory, built from its own saved notes. Nothing here trades.

The briefing already carries the last few notes and the owner's rule decisions. This adds
three things those cannot (decided 2026-10-09, instead of a vector store: the notes are a
few hundred structured records a year, and every question asked of them is "what did I say
about this ticker" or "how did that turn out", which a lookup answers exactly):

  ticker_history   for each name in today's book or top 100, every past note line that
                   mentions it, newest first
  watch_scorecard  each past watch item with the price that day and 5 and 20 snapshots
                   later, and what the agent did with the name since -- the analyst's own
                   track record, in numbers, not graded for it
  digest           notes older than the recent window, one line per month

Reads analyst_notes.jsonl, the snapshot directory and the fills ledger. Writes nothing.
"""

import glob
import os
import re

HISTORY_PER_TICKER = 4
HISTORY_TEXT_CHARS = 280
SCORE_AFTER = (5, 20)          # snapshots after the note's own
SCORECARD_ITEMS = 40
RECENT_WINDOW = 10             # notes newer than this are in analyst_memory already


def _mentions(text: str, ticker: str) -> bool:
    return re.search(r"(?<![A-Z])%s(?![A-Z])" % re.escape(ticker), text or "") is not None


def ticker_history(past: list, tickers, day: str, per: int = HISTORY_PER_TICKER) -> dict:
    """{ticker: [{date, kind, text}]} from notes before `day`, newest first."""
    out = {}
    for n in sorted((p for p in past if (p.get("date") or "") < day),
                    key=lambda p: p["date"], reverse=True):
        lines = [("watch", w.get("ticker"), w.get("why", "")) for w in n.get("watch") or []]
        lines += [(o.get("kind", "observation"), None, o.get("text", ""))
                  for o in n.get("observations") or []]
        lines += [("rule suggestion", None, "%s: %s" % (s.get("rule", ""), s.get("evidence", "")))
                  for s in n.get("rule_suggestions") or []]
        for t in tickers:
            got = out.setdefault(t, [])
            if len(got) >= per:
                continue
            for kind, tk, text in lines:
                if tk == t or (tk is None and _mentions(text, t)):
                    got.append({"date": n["date"], "kind": kind,
                                "text": text[:HISTORY_TEXT_CHARS]})
                    if len(got) >= per:
                        break
    return {t: v for t, v in out.items() if v}


class Prices:
    """Close by ticker for each snapshot, loaded once and only when asked."""

    def __init__(self, snapshot_dir: str, loader=None):
        import universe_source as us
        self.loader = loader or (lambda p: us.load_local(p))
        paths = sorted(glob.glob(os.path.join(snapshot_dir, "universe_*.json.gz")))
        self.dates = [os.path.basename(p)[9:19] for p in paths]
        self.paths = dict(zip(self.dates, paths))
        self._cache = {}

    def on(self, date: str) -> dict:
        if date not in self._cache:
            _, rows = self.loader(self.paths[date])
            self._cache[date] = {r["ticker"]: r.get("price") for r in rows}
        return self._cache[date]

    def index_at_or_before(self, date: str):
        i = None
        for k, d in enumerate(self.dates):
            if d <= date:
                i = k
        return i


def watch_scorecard(past: list, day: str, prices: Prices, fills: list) -> dict:
    """Each past watch item, what the price did after it, and what the agent did."""
    items = []
    for n in sorted((p for p in past if (p.get("date") or "") < day), key=lambda p: p["date"]):
        i = prices.index_at_or_before(n["date"])
        for w in n.get("watch") or []:
            t = w.get("ticker")
            if not t:
                continue
            row = {"date": n["date"], "ticker": t, "why": (w.get("why") or "")[:160]}
            if i is not None:
                then = prices.on(prices.dates[i]).get(t)
                row["price_then"] = then
                for k in SCORE_AFTER:
                    j = i + k
                    if then and j < len(prices.dates) and prices.dates[j] <= day:
                        later = prices.on(prices.dates[j]).get(t)
                        if later:
                            row["change_%d_snapshots_pct" % k] = round((later / then - 1) * 100, 1)
            acts = [{"date": (f.get("last_transaction_at") or f.get("created_at") or "")[:10],
                     "side": f.get("side"), "shares": f.get("cumulative_quantity"),
                     "price": f.get("average_price"),
                     "by": "owner" if f.get("placed_agent") == "user" else "agent"}
                    for f in fills if f.get("symbol") == t and f.get("state") == "filled"
                    and n["date"] < (f.get("last_transaction_at") or f.get("created_at") or "")[:10] <= day]
            row["fills_since"] = sorted(acts, key=lambda a: a["date"])
            items.append(row)
    items = items[-SCORECARD_ITEMS:]
    summary = {}
    for k in SCORE_AFTER:
        moves = [r["change_%d_snapshots_pct" % k] for r in items
                 if "change_%d_snapshots_pct" % k in r]
        if moves:
            summary["after_%d_snapshots" % k] = {
                "scored": len(moves), "fell": sum(1 for m in moves if m < 0),
                "rose": sum(1 for m in moves if m > 0),
                "median_pct": sorted(moves)[len(moves) // 2]}
    return {"items": items, "summary": summary}


def digest(past: list, day: str, recent: int = RECENT_WINDOW) -> list:
    """Notes older than the recent window, one entry per month."""
    older = sorted((p for p in past if (p.get("date") or "") < day), key=lambda p: p["date"])
    older = older[:-recent] if len(older) > recent else []
    months = {}
    for n in older:
        m = months.setdefault(n["date"][:7], {"month": n["date"][:7], "notes": 0,
                                              "headlines": [], "watched": {},
                                              "suggested_rules": []})
        m["notes"] += 1
        m["headlines"].append("%s: %s" % (n["date"][5:], (n.get("headline") or "")[:140]))
        for w in n.get("watch") or []:
            if w.get("ticker"):
                m["watched"][w["ticker"]] = m["watched"].get(w["ticker"], 0) + 1
        for s in n.get("rule_suggestions") or []:
            if s.get("rule") and s["rule"] not in m["suggested_rules"]:
                m["suggested_rules"].append(s["rule"])
    return [months[k] for k in sorted(months)]
