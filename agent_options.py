#!/usr/bin/env python3
"""The cash-secured put the agent could sell instead of each new buy. Report-only.

REPORT-ONLY (since 2026-12-15). Nothing here places, sizes or changes an order, and no
rule reads what it writes. The idea under test: rather than rest a buy limit under fair
value, sell a put at or below that price about a month out and keep the premium while
waiting. Before any rule could do that, a few weeks of these lines should show whether the
book's small value names have options worth selling at all -- open interest, the bid-ask
spread, and what the premium pays against the cash a contract ties up. The backtest lab
has no option prices, so this record is the only evidence there will be.

THE SIZE PROBLEM IS PRINTED, NOT HIDDEN. One contract is 100 shares, so a put's collateral
is its strike x 100, and the book's slots are about $600. Every line says how many slots
the contract would take; most will say several.

READ-ONLY TOOLS, ONE PER SESSION, as in agent_fetch: chains, instruments and quotes, names
spelled out in full. No order tool is in reach of this module.

WHICH NAMES. New positions with a buy waiting -- placed today or on an earlier run -- and
not top-ups of held names, matching agent_brief.pending_buys. At most MAX_NAMES a run,
because each name costs three broker sessions.

WHICH CONTRACT. The expiry nearest TARGET_DTE days inside [MIN_DTE, MAX_DTE], and on it the
highest put strike at or below the agent's own buy price: assignment then buys the stock
no higher than the planner was already willing to pay. The premium counted is the bid,
what a seller could get now, not the mark.
"""

import argparse
import datetime
import json
import os
import sys

import agent_fetch as af

TARGET_DTE = 35
MIN_DTE = 21
MAX_DTE = 70
MAX_NAMES = 6
MAX_INSTRUMENT_PAGES = 5
OUT = "options_%s.json"


def tools(prefix: str = None) -> dict:
    """Read-only, spelled out in full; see agent_fetch.tools for why never a wildcard."""
    p = prefix or af.MCP_PREFIX
    return {"chains": p + "get_option_chains",
            "instruments": p + "get_option_instruments",
            "quotes": p + "get_option_quotes"}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def candidates(plan: dict) -> list:
    """[(ticker, buy price)] for new names with a buy waiting, earlier runs' first."""
    held = {b["ticker"] for b in plan.get("positions") or []}
    waiting = [(o["ticker"], o.get("price")) for o in plan.get("open_buys") or []]
    waiting += [(i["ticker"], i.get("limit_price")) for i in plan.get("items") or []
                if i.get("action") == "place_buy"]
    out, seen = [], set()
    for t, px in waiting:
        if t in held or t in seen or _f(px) is None:
            continue
        seen.add(t)
        out.append((t, _f(px)))
    return out


def pick_expiry(dates: list, today: str):
    """(date, days to expiry) nearest TARGET_DTE within the window, or None."""
    d0 = datetime.date.fromisoformat(today)
    inside = []
    for d in dates or []:
        try:
            dte = (datetime.date.fromisoformat(d) - d0).days
        except ValueError:
            continue
        if MIN_DTE <= dte <= MAX_DTE:
            inside.append((abs(dte - TARGET_DTE), dte, d))
    if not inside:
        return None
    _, dte, d = min(inside)
    return d, dte


def pick_strike(instruments: list, buy_price: float):
    """The tradable put with the highest strike at or below the buy price, or None."""
    ok = [i for i in instruments
          if i.get("type") == "put" and i.get("state", "active") == "active"
          and i.get("tradability", "tradable") == "tradable"
          and _f(i.get("strike_price")) is not None
          and _f(i["strike_price"]) <= buy_price + 1e-9]
    return max(ok, key=lambda i: _f(i["strike_price"])) if ok else None


def line(ticker: str, buy_price: float, slot: float, inst: dict, quote: dict,
         expiry: str, dte: int) -> dict:
    """The numbers for one put, from its instrument row and quote."""
    strike = _f(inst["strike_price"])
    bid, ask, mark = (_f(quote.get(k)) for k in ("bid_price", "ask_price", "mark_price"))
    collateral = strike * 100
    out = {"ticker": ticker, "buy_price": buy_price, "expiry": expiry, "dte": dte,
           "strike": strike, "bid": bid, "ask": ask, "mark": mark,
           "open_interest": quote.get("open_interest"), "volume": quote.get("volume"),
           "delta": _f(quote.get("delta")), "iv": _f(quote.get("implied_volatility")),
           "quote_at": quote.get("updated_at"),
           "collateral": round(collateral, 2),
           "slots_needed": round(collateral / slot, 1) if slot else None}
    if bid and bid > 0:
        ret = bid / strike
        out.update(premium=round(bid * 100, 2), return_pct=round(ret * 100, 2),
                   annualized_pct=round(ret * 365 / dte * 100, 1),
                   cost_if_assigned=round(strike - bid, 2),
                   below_buy_price_pct=round((1 - (strike - bid) / buy_price) * 100, 1))
    else:
        out["note"] = "no bid: nothing to sell into"
    if bid is not None and ask and mark:
        out["spread_pct_of_mark"] = round((ask - bid) / mark * 100, 0)
    return out


def _data(pl: dict) -> dict:
    d = pl.get("data")
    return d if isinstance(d, dict) else {}


def put_line(ticker: str, buy_price: float, slot: float, today: str, *, caller,
             T: dict) -> dict:
    chains = _data(caller(T["chains"], {"underlying_symbol": ticker})).get("chains") or []
    dates = sorted({d for c in chains if c.get("symbol") == ticker and c.get("can_open_position", True)
                    for d in c.get("expiration_dates") or []})
    if not chains:
        return {"ticker": ticker, "buy_price": buy_price, "note": "no listed options"}
    got = pick_expiry(dates, today)
    if not got:
        return {"ticker": ticker, "buy_price": buy_price,
                "note": "no expiry %d-%d days out (has %s)" % (MIN_DTE, MAX_DTE,
                                                                ", ".join(dates) or "none")}
    expiry, dte = got
    insts, cursor = [], None
    for _ in range(MAX_INSTRUMENT_PAGES):
        args = {"chain_symbol": ticker, "expiration_dates": expiry, "type": "put"}
        if cursor:
            args["cursor"] = cursor
        d = _data(caller(T["instruments"], args))
        insts += d.get("instruments") or []
        cursor = d.get("next")
        if not cursor:
            break
    inst = pick_strike(insts, buy_price)
    if not inst:
        low = min((_f(i.get("strike_price")) for i in insts
                   if _f(i.get("strike_price")) is not None), default=None)
        return {"ticker": ticker, "buy_price": buy_price, "expiry": expiry, "dte": dte,
                "note": "no put strike at or below %.2f (lowest %s)"
                        % (buy_price, "%.2f" % low if low is not None else "none")}
    res = _data(caller(T["quotes"], {"instrument_ids": [inst["id"]]})).get("results") or []
    quote = next((r.get("quote") or {} for r in res
                  if (r.get("quote") or {}).get("instrument_id") == inst["id"]), None)
    if quote is None:
        return {"ticker": ticker, "buy_price": buy_price, "expiry": expiry, "dte": dte,
                "strike": _f(inst["strike_price"]), "note": "no quote"}
    return line(ticker, buy_price, slot, inst, quote, expiry, dte)


def collect(plan: dict, *, caller=None, T: dict = None, log=print) -> list:
    caller = caller or af.call
    T = T or tools()
    today = plan.get("generated_for") or datetime.date.today().isoformat()
    slot = _f(plan.get("slot")) or 0.0
    names = candidates(plan)
    out = []
    for t, px in names[:MAX_NAMES]:
        try:
            out.append(put_line(t, px, slot, today, caller=caller, T=T))
        except Exception as e:              # noqa: BLE001 -- one name's failure is its own
            out.append({"ticker": t, "buy_price": px, "note": "skipped: %s" % str(e)[:160]})
        log(text(out[-1]))
    for t, px in names[MAX_NAMES:]:
        out.append({"ticker": t, "buy_price": px, "note": "not checked (over %d names)"
                    % MAX_NAMES})
    return out


def text(r: dict) -> str:
    head = "%s put" % r["ticker"]
    if r.get("strike") is None or r.get("note") and "premium" not in r:
        bits = [head]
        if r.get("strike") is not None:
            bits.append("%s %.2f" % (r.get("expiry"), r["strike"]))
        return "  ".join(bits + [r.get("note") or ""]).rstrip()
    return ("%s %s %.2f (%dd): bid %.2f ask %.2f, OI %s, $%.0f premium = %.2f%% "
            "(%.1f%%/yr), assigned at %.2f vs buy %.2f; ties up $%.0f = %.1f slots"
            % (head, r["expiry"], r["strike"], r["dte"], r["bid"], r["ask"] or 0,
               r.get("open_interest"), r["premium"], r["return_pct"], r["annualized_pct"],
               r["cost_if_assigned"], r["buy_price"], r["collateral"],
               r["slots_needed"] or 0))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Report-only: the put each new buy could be.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--mcp-prefix", default=af.MCP_PREFIX)
    a = ap.parse_args(argv)
    try:
        with open(a.plan) as fh:
            plan = json.load(fh)
        day = plan.get("generated_for") or datetime.date.today().isoformat()
        lines = collect(plan, T=tools(a.mcp_prefix))
        path = os.path.join(os.path.dirname(os.path.abspath(a.plan)), OUT % day)
        with open(path, "w") as fh:
            json.dump({"date": day, "slot": plan.get("slot"), "puts": lines}, fh, indent=1)
            fh.write("\n")
        print("options: %d name(s) checked, %d with a put to sell"
              % (len(lines), sum(1 for r in lines if "premium" in r)))
    except Exception as e:                  # noqa: BLE001 -- advisory; never fail the run
        print("options: skipped (%s)" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
