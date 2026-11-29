#!/usr/bin/env python3
"""Closed trades of the value book, rebuilt from broker fills.

The broker is the record of what was paid and received; the state file is not (NUTX and LPG
were traded before it tracked them and are missing from it). So the log is built from fills
alone, and the fills are kept in a ledger that outlives the fetch step's 30-day window.

A TRADE runs from the fill that opens a position to the fill that brings it back to zero.
Adds and partial sales in between belong to the same trade. A position still open is not a
trade yet -- the holdings section covers it.

WHY A START DATE. The account traded other strategies before the value book. Its first buy
was STNG on 2026-08-24, and every position opened from then on was a value pick, while
everything opened before (ANF, WSM, PAHC on 08-20 and earlier) belonged to the earnings
rotation. A trade is in the log when it was OPENED on or after VALUE_SINCE.

WHY EACH SALE HAPPENED, from the shape and date of the closing order:
  - a day-only (GFD) sell from BREAK_RULE_SINCE on is the agent's thesis-break sale, the
    only order it places as GFD. Hand sales before then used GFD too (the 09-04 rotation
    out of KMT, PAA, STNG and T), which is why the date matters;
  - a limit sell from VALUATION_RULES_SINCE on is a fair-value exit, the standing GTC sell
    every holding carries;
  - anything earlier was sold by hand under rules the book no longer uses;
  - a sale placed in the Robinhood app itself (placed_agent "user") is sold by hand.
"""

import json
import os

VALUE_SINCE = "2026-08-24"
VALUATION_RULES_SINCE = "2026-09-14"
BREAK_RULE_SINCE = "2026-10-05"
DUST = 1e-6                     # fractional leftovers below this are a closed position

REASON_BREAK = "thesis break"
REASON_FAIR = "fair-value exit"
REASON_MANUAL = "manual, before the valuation rules"
REASON_HAND = "sold by hand"


def _orders(payload) -> list:
    if not payload:
        return []
    if isinstance(payload, list):
        return payload
    return (payload.get("data") or payload).get("orders") or []


def _when(o: dict) -> str:
    return o.get("last_transaction_at") or o.get("created_at") or ""


def load_ledger(path: str) -> dict:
    """{order_id: order} of every filled order seen so far."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def update_ledger(path: str, fills) -> dict:
    """Merge filled orders into the ledger by order id. A later copy of an order wins."""
    ledger = load_ledger(path)
    added = 0
    for o in _orders(fills):
        if o.get("state", "filled") != "filled" or not o.get("id"):
            continue
        if o["id"] not in ledger:
            added += 1
        ledger[o["id"]] = o
    if added or not os.path.exists(path):
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(ledger, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    return ledger


def reason(sell: dict) -> str:
    # A sale placed in the Robinhood app, not through the MCP connector, is the user's own
    # call whatever its shape: the 2026-10-06 FRO and MCY sales were GFD and would
    # otherwise read as thesis breaks.
    if sell.get("placed_agent") == "user":
        return REASON_HAND
    day = _when(sell)[:10]
    gfd = (sell.get("time_in_force") or "").lower() == "gfd"
    if gfd and day >= BREAK_RULE_SINCE:
        return REASON_BREAK
    if not gfd and day >= VALUATION_RULES_SINCE and sell.get("type") == "limit":
        return REASON_FAIR
    return REASON_MANUAL


def closed_trades(ledger) -> list:
    """Every round trip opened on or after VALUE_SINCE and since closed, oldest exit first."""
    orders = sorted(ledger.values() if isinstance(ledger, dict) else ledger, key=_when)
    open_ = {}
    out = []
    for o in orders:
        try:
            qty = float(o.get("cumulative_quantity") or 0)
            px = float(o.get("average_price") or 0)
        except ValueError:
            continue
        if qty <= 0 or px <= 0:
            continue
        t = o.get("symbol")
        tr = open_.get(t)
        if o.get("side") == "buy":
            if tr is None:
                tr = open_[t] = {"ticker": t, "opened": _when(o)[:10], "held": 0.0,
                                 "bought": 0.0, "cost": 0.0, "sold": 0.0, "proceeds": 0.0}
            tr["held"] += qty
            tr["bought"] += qty
            tr["cost"] += qty * px
        elif o.get("side") == "sell" and tr is not None:
            tr["held"] -= qty
            tr["sold"] += qty
            tr["proceeds"] += qty * px
            if tr["held"] <= DUST:
                del open_[t]
                if tr["opened"] >= VALUE_SINCE:
                    out.append(_finish(tr, o))
    return sorted(out, key=lambda r: (r["closed"], r["ticker"]))


def _finish(tr: dict, last_sell: dict) -> dict:
    import datetime
    entry = tr["cost"] / tr["bought"]
    exit_ = tr["proceeds"] / tr["sold"]
    # P&L on the shares actually sold. Equal to bought for every trade so far; a sliver of
    # fractional dust would otherwise read as a loss.
    pnl = tr["proceeds"] - entry * tr["sold"]
    closed = _when(last_sell)[:10]
    days = (datetime.date.fromisoformat(closed)
            - datetime.date.fromisoformat(tr["opened"])).days
    return {"ticker": tr["ticker"], "opened": tr["opened"], "closed": closed,
            "shares": round(tr["sold"], 6), "entry": round(entry, 4), "exit": round(exit_, 4),
            "pnl": round(pnl, 2), "return_pct": round((exit_ / entry - 1) * 100, 2),
            "days": days, "reason": reason(last_sell)}


def summary(trades: list) -> dict:
    if not trades:
        return {}
    wins = [t for t in trades if t["pnl"] > 0]
    return {"count": len(trades), "wins": len(wins),
            "win_rate_pct": round(len(wins) / len(trades) * 100, 1),
            "pnl": round(sum(t["pnl"] for t in trades), 2),
            "avg_return_pct": round(sum(t["return_pct"] for t in trades) / len(trades), 2),
            "avg_days": round(sum(t["days"] for t in trades) / len(trades), 1),
            "by_reason": {r: round(sum(t["pnl"] for t in trades if t["reason"] == r), 2)
                          for r in sorted({t["reason"] for t in trades})}}


def closed_since(trades: list, after: str, through: str) -> list:
    """Trades that closed in (after, through]: what is new since the previous run."""
    return [t for t in trades if after < t["closed"] <= through]
