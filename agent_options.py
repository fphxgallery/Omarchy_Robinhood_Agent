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

THE PAPER SPREAD LEDGER (since 2026-12-15). A single put ties up 8-10 slots, so the shape
that could fit is a put credit spread: sell that put, buy the next strike down, and the
most it can lose is the width less the credit. Nothing is placed. Each usable line opens a
pretend spread at the mid prices in PAPER_LEDGER (runs dir); every run marks the open ones
from live quotes and closes them by fixed rules -- half the credit kept, a loss of twice
the credit, or a week before expiry. The pretend sleeve may only risk the cash above the
book's cash target, as a real one would. After some weeks the ledger says what a lab
replay cannot: how often these lose, how badly, and what they earn on the cash at risk.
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

# Paper spreads.
PAPER_LEDGER = "paper_spreads.json"
MIN_OPEN_INTEREST = 10          # a short leg thinner than this is no market
TAKE_PROFIT = 0.5               # close when the debit to close is half the credit or less
STOP_MULT = 3.0                 # close when the debit reaches 3x the credit (lost 2x)
EXIT_DTE = 7                    # close a week before expiry, ahead of the gamma week
QUOTE_BATCH = 20                # the quotes tool's limit for full answers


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
    long_inst = next_lower(insts, inst)
    ids = [inst["id"]] + ([long_inst["id"]] if long_inst else [])
    quotes = quotes_by_id(caller(T["quotes"], {"instrument_ids": ids}))
    quote = quotes.get(inst["id"])
    if quote is None:
        return {"ticker": ticker, "buy_price": buy_price, "expiry": expiry, "dte": dte,
                "strike": _f(inst["strike_price"]), "note": "no quote"}
    out = line(ticker, buy_price, slot, inst, quote, expiry, dte)
    if long_inst and quotes.get(long_inst["id"]) is not None:
        out["spread"] = spread(inst, quote, long_inst, quotes[long_inst["id"]])
    return out


def next_lower(instruments: list, short: dict):
    """The tradable put one strike below the short leg, or None."""
    k = _f(short["strike_price"])
    below = [i for i in instruments if i is not short and i.get("type") == "put"
             and i.get("state", "active") == "active"
             and i.get("tradability", "tradable") == "tradable"
             and _f(i.get("strike_price")) is not None and _f(i["strike_price"]) < k - 1e-9]
    return max(below, key=lambda i: _f(i["strike_price"])) if below else None


def quotes_by_id(pl: dict) -> dict:
    return {(r.get("quote") or {}).get("instrument_id"): r.get("quote")
            for r in _data(pl).get("results") or [] if r.get("quote")}


def mid(q: dict):
    bid, ask = _f(q.get("bid_price")) or 0.0, _f(q.get("ask_price")) or 0.0
    if ask <= 0:
        return None
    return (bid + ask) / 2


def spread(short: dict, sq: dict, long: dict, lq: dict) -> dict:
    """The put credit spread short/long, priced at the mids, and at the natural (worst) fill."""
    ks, kl = _f(short["strike_price"]), _f(long["strike_price"])
    ms, ml = mid(sq), mid(lq)
    out = {"short_id": short["id"], "long_id": long["id"], "long_strike": kl,
           "width": round(ks - kl, 2),
           "long_bid": _f(lq.get("bid_price")), "long_ask": _f(lq.get("ask_price"))}
    if ms is None or ml is None:
        out["note"] = "a leg has no ask"
        return out
    credit = round(ms - ml, 2)
    out.update(credit_mid=credit,
               credit_natural=round((_f(sq.get("bid_price")) or 0) - (_f(lq.get("ask_price")) or 0), 2),
               max_loss=round((ks - kl - credit) * 100, 2))
    return out


def usable(r: dict, slot: float):
    """Why this line cannot open a paper spread, or None when it can."""
    sp = r.get("spread")
    if "premium" not in r:
        return r.get("note") or "no bid on the put"
    if (r.get("open_interest") or 0) < MIN_OPEN_INTEREST:
        return "open interest %s under %d" % (r.get("open_interest"), MIN_OPEN_INTEREST)
    if not sp or sp.get("credit_mid") is None:
        return (sp or {}).get("note") or "no lower strike to buy"
    if sp["credit_mid"] <= 0:
        return "no credit at the mids"
    if r.get("ask") and r.get("bid") is not None and r["ask"] - r["bid"] > sp["credit_mid"]:
        return "the put's bid-ask is wider than the spread's credit"
    if slot and sp["max_loss"] > slot:
        return "max loss %.0f is more than a slot (%.0f)" % (sp["max_loss"], slot)
    return None


def load_ledger(path: str) -> dict:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"spreads": []}


def _close(s: dict, today: str, debit: float, why: str):
    debit = max(0.0, min(debit, s["width"]))
    s.update(status="closed", closed=today, exit_debit=round(debit, 2), exit_reason=why,
             pnl=round((s["credit"] - debit) * 100, 2))


def mark_open(led: dict, today: str, *, caller, T: dict, log=print) -> None:
    """Price every open paper spread from live quotes and close the ones a rule says to."""
    open_ = [s for s in led["spreads"] if s["status"] == "open"]
    ids = [i for s in open_ for i in (s["short_id"], s["long_id"])]
    quotes = {}
    for k in range(0, len(ids), QUOTE_BATCH):
        quotes.update(quotes_by_id(caller(T["quotes"], {"instrument_ids": ids[k:k + QUOTE_BATCH]})))
    d0 = datetime.date.fromisoformat(today)
    for s in open_:
        dte = (datetime.date.fromisoformat(s["expiry"]) - d0).days
        sq, lq = quotes.get(s["short_id"]), quotes.get(s["long_id"])
        ms, ml = (mid(sq) if sq else None), (mid(lq) if lq else None)
        if ms is None or ml is None:
            if dte <= 0:
                last = s["marks"][-1]["debit"] if s.get("marks") else s["credit"]
                _close(s, today, last, "expired with no quote; closed at the last mark")
                log(paper_text(s))
            continue
        debit = round(ms - ml, 2)
        s.setdefault("marks", []).append({"date": today, "debit": debit})
        if debit <= s["credit"] * TAKE_PROFIT:
            _close(s, today, debit, "kept half the credit")
        elif debit >= s["credit"] * STOP_MULT:
            _close(s, today, debit, "loss reached twice the credit")
        elif dte <= EXIT_DTE:
            _close(s, today, debit, "a week to expiry")
        if s["status"] == "closed":
            log(paper_text(s))


def open_new(led: dict, lines: list, today: str, slot: float, budget: float,
             log=print) -> None:
    """A pretend spread on each usable line, one per name, within the cash budget."""
    held = {s["ticker"] for s in led["spreads"] if s["status"] == "open"}
    at_risk = sum(s["max_loss"] for s in led["spreads"] if s["status"] == "open")
    for r in lines:
        why = usable(r, slot)
        if why is None and r["ticker"] in held:
            why = "a paper spread is already open"
        if why is None and at_risk + r["spread"]["max_loss"] > budget:
            why = "over the sleeve's cash (%.0f at risk of %.0f)" % (at_risk, budget)
        r["paper"] = why or "opened"
        if why:
            continue
        sp = r["spread"]
        s = {"ticker": r["ticker"], "opened": today, "expiry": r["expiry"],
             "short_strike": r["strike"], "long_strike": sp["long_strike"],
             "short_id": sp["short_id"], "long_id": sp["long_id"], "width": sp["width"],
             "credit": sp["credit_mid"], "credit_natural": sp["credit_natural"],
             "max_loss": sp["max_loss"], "buy_price": r["buy_price"], "status": "open",
             "marks": []}
        led["spreads"].append(s)
        held.add(r["ticker"])
        at_risk += s["max_loss"]
        log("paper: opened %s %s %.2f/%.2f put spread for %.2f credit, max loss %.0f"
            % (s["ticker"], s["expiry"], s["short_strike"], s["long_strike"], s["credit"],
               s["max_loss"]))


def paper_text(s: dict) -> str:
    return ("paper: closed %s %.2f/%.2f (%s): %+.0f, %s"
            % (s["ticker"], s["short_strike"], s["long_strike"], s["opened"], s["pnl"],
               s["exit_reason"]))


def summary(led: dict) -> dict:
    """What the paper sleeve has done so far, for the briefing."""
    closed = [s for s in led["spreads"] if s["status"] == "closed"]
    open_ = [s for s in led["spreads"] if s["status"] == "open"]
    risked = sum(s["max_loss"] for s in closed)
    return {"since": min((s["opened"] for s in led["spreads"]), default=None),
            "open": len(open_), "closed": len(closed),
            "wins": sum(1 for s in closed if s["pnl"] > 0),
            "pnl": round(sum(s["pnl"] for s in closed), 2),
            "worst": min((s["pnl"] for s in closed), default=None),
            "return_on_risk_pct": round(sum(s["pnl"] for s in closed) / risked * 100, 1)
            if risked else None,
            "at_risk_now": round(sum(s["max_loss"] for s in open_), 2),
            "open_spreads": [{k: s.get(k) for k in ("ticker", "opened", "expiry",
                                                    "short_strike", "long_strike", "credit",
                                                    "max_loss")}
                             | {"last_debit": s["marks"][-1]["debit"] if s.get("marks")
                                else None} for s in open_],
            "recent_closed": [{k: s.get(k) for k in ("ticker", "opened", "closed", "credit",
                                                     "exit_debit", "pnl", "exit_reason")}
                              for s in closed[-5:]]}


def sleeve_budget(plan: dict) -> float:
    """Cash above the book's cash target: what a real sleeve could risk without the stocks."""
    import agent_value as av
    acct, cash = _f(plan.get("account_value")) or 0.0, _f(plan.get("cash")) or 0.0
    return max(0.0, round(cash - acct * av.CASH_TARGET_PCT / 100.0, 2))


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
    ap.add_argument("--runs-dir", default=os.path.expanduser("~/stock_agent_runs"))
    a = ap.parse_args(argv)
    try:
        with open(a.plan) as fh:
            plan = json.load(fh)
        day = plan.get("generated_for") or datetime.date.today().isoformat()
        T = tools(a.mcp_prefix)
        lines = collect(plan, T=T)
        paper = None
        try:
            lpath = os.path.join(a.runs_dir, PAPER_LEDGER)
            led = load_ledger(lpath)
            mark_open(led, day, caller=af.call, T=T)
            open_new(led, lines, day, _f(plan.get("slot")) or 0.0, sleeve_budget(plan))
            tmp = lpath + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(led, fh, indent=1)
                fh.write("\n")
            os.replace(tmp, lpath)
            paper = summary(led)
        except Exception as e:              # noqa: BLE001 -- the lines still get written
            print("options: paper ledger skipped (%s)" % e, file=sys.stderr)
        path = os.path.join(os.path.dirname(os.path.abspath(a.plan)), OUT % day)
        with open(path, "w") as fh:
            json.dump({"date": day, "slot": plan.get("slot"), "puts": lines,
                       "paper_spreads": paper}, fh, indent=1)
            fh.write("\n")
        print("options: %d name(s) checked, %d with a put to sell"
              % (len(lines), sum(1 for r in lines if "premium" in r)))
        if paper:
            print("paper spreads: %d open (%.0f at risk), %d closed, %d won, %+.0f"
                  % (paper["open"], paper["at_risk_now"], paper["closed"], paper["wins"],
                     paper["pnl"]))
    except Exception as e:                  # noqa: BLE001 -- advisory; never fail the run
        print("options: skipped (%s)" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
