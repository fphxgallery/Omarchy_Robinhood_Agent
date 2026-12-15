#!/usr/bin/env python3
"""Decide what the value book should do today, and write it down as a plan.

WHY THIS EXISTS. Every order this account has placed was decided in a conversation and
typed by hand. That worked while the book was six names and the rules were still being
argued about, but it does not survive being run every day: the sizing arithmetic, the
fair-value exits and the gate checks are all mechanical, and mechanical work done by hand
drifts. FRO's exit sat 5.6% below fair value for five days because nobody recomputed it.

WHAT THIS IS AND IS NOT. This module DECIDES. It does not trade. It reads a snapshot, the
intent file and three broker payloads, and writes a typed plan plus a report. Something
else -- a thin executor with broker access -- reads that plan and places exactly what it
names. The split is the whole design:

  JUDGMENT IS DETERMINISTIC AND LIVES HERE. Slot arithmetic, buy-below comparisons, exit
  pricing, gate checks. All of it is arithmetic over a snapshot, all of it is testable
  against fixtures, and none of it needs a model. A model in this path would add no
  judgment and would make the decisions unreproducible.

  CAPABILITY LIVES IN THE EXECUTOR. This file has no credentials and no network call to a
  broker. It cannot place an order by construction, the same property portfolio_reconcile.py
  has and for the same reason.

WHAT IT DECIDES THAT IT USED TO LEAVE TO A HUMAN. Both were reporting-only until
2026-10-05, and both became rules on the owner's instruction:

  A CONFIRMED THESIS BREAK IS SOLD. A quality gate failing is a fact about the business,
  and the book's whole premise is that the business is why it is owned. But one snapshot
  is not proof -- Finviz data glitches, and HRTG twice fell out of the screen over a bad
  earnings date -- so the SAME gate must fail on two consecutive snapshots before anything
  is sold. The sale is a day limit 3% under the close: it fills at the open unless the stock
  gaps lower than that, and never sells below it. If it does not fill, it expires and the
  next run prices it again off the new close.

  AN EMPTY SLOT IS FILLED, AND FILLED FOR DIVERSIFICATION. When the book holds fewer than
  SLOTS names, the best-ranked name that passes every gate and trades at or below its
  buy-below price is bought -- subject to no sector holding more than four names, the
  emerging-market limits, no
  industry more than one (related insurance lines, and all oil & gas, count as one), a sector the book
  does not hold beating one it does when its name ranks in the screen's top 30, and no
  re-buying a name sold within thirty days. If nothing qualifies, the slot stays cash and the report says so. Nothing is
  bought to fill space.

So the plan holds five kinds of item: a missing exit, an exit priced below current fair
value, a top-up of a held name below buy-below, a sale on a confirmed thesis break, and a
new position in an empty slot.

BUY PRICING (option B). The after-close run cannot follow the book's usual entry rule --
a marketable limit at the ask -- because there is no ask after the close. So a planned buy
is a GTC limit at the snapshot's closing price: the exact price the screener evaluated. It
fills if the market opens at or below that level and otherwise waits. An unfilled buy costs
nothing; a fill at an unexamined open is how an entry ends up above buy-below, which is how
FRO was bought 2.6% too high. The alternative -- a second pre-open run that prices against
a live ask -- is a scheduling change, not a code change, and is not implemented here.
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import sys
import uuid
from typing import Optional

import universe_screen as us

# --- the shape of the book ----------------------------------------------------------------
# The book is SLOTS equal slots; a new position's target is account value / SLOTS. Was 8
# until 2026-10-06, raised to 10 ahead of a $1,700 deposit. Holdings bought under 8 keep the
# target_total they were bought with; only new positions get the smaller slot. Raised to 20
# on 2026-10-07 after a $5,000 deposit, keeping the slot near $500.
#
# EQUAL WEIGHT BY CURRENT VALUE (the owner's call, 2026-10-31). Every holding's target is the
# current slot, whatever it was bought with, and room is measured at today's price, not cost.
# So a holding that fell can be topped up -- still only under buy-below, with a buy of 10%+ of
# a slot, after new positions -- and one TRIM_OVER_PCT over its slot is trimmed back to it.
# The full sale at fair value is unchanged. A replay of 2026-08-14..10-30 had this about 0.6
# points behind the old rules, within noise, with a much more even book
# (backtests/equal_weight).
#
# CASH_TARGET_PCT of the account stays in cash: slots add up to the rest, and no buy spends
# into it (the owner's call, 2026-10-31).
SLOTS = 25
CASH_TARGET_PCT = 5.0
TRIM_OVER_PCT = 20.0
TRIM_DISCOUNT_PCT = 1.0       # the trim's day limit under the close, so it fills at the open


def effective_target(recorded, slot: float):
    """The current slot; None stays None (a holding with no state record gets no top-up)."""
    return None if recorded is None else slot


def trim_shares(shares: float, price: float, slot: float) -> int:
    """Whole shares to sell to bring a holding back to its slot, or 0 if not over enough."""
    if price <= 0 or shares != int(shares) or shares * price < slot * (1 + TRIM_OVER_PCT / 100.0):
        return 0
    return int(math.floor((shares * price - slot) / price))

# An exit is repriced UP at once and DOWN only on confirmation. When forward estimates
# improve, fair value rises and the standing sell is leaving money on the table -- FRO on
# 2026-09-28 -- so it is raised the same day. When estimates are cut, the exit is the
# strategy's own target and should follow fair value down too, or every exit drifts above
# what the agent thinks the name is worth and positions are held past the point the rules
# say to sell (APAM, 2026-10-09: fair 46.84, exit 48.38). One day's estimate is noisy, so a
# cut is acted on only when fair value sits at least REPRICE_LOWER_PCT under the exit on
# REPRICE_LOWER_SNAPSHOTS snapshots in a row (decided 2026-10-09; it was "never lowered"
# until then). The exit moves to the HIGHEST of those fair values, the smallest cut all of
# them agree on. If that is below the price, the sell fills at once: the name is then over
# the agent's own estimate of its worth, which is a sale under these rules.
REPRICE_RAISE_PCT = 1.0          # ignore moves smaller than this; they are noise
REPRICE_DROP_REPORT_PCT = 1.0    # report a fair value that fell by at least this much
REPRICE_LOWER_PCT = 3.0
# A holding under an agreed cash deal (deals.json, entered by the owner) is pinned near the
# offer, so its fair-value exit cannot fill. Its exit becomes a GTC limit this far under the
# offer: it fills as the gap closes into completion, without tendering (decided 2026-11-10,
# DDI at $16.25). An entry is {"offer": 16.25, "note": "...", "expires": "2026-12-10"}; the
# optional expires date only feeds the stale-entry flag (agent_filings.stale_deals).
DEAL_DISCOUNT_PCT = 1.5
REPRICE_LOWER_SNAPSHOTS = 3

# Just reported, not yet posted. Finviz takes a day or so to move its trailing figures after
# a report, so the evening a company reports, the screen still prices it on last quarter
# (VISN, 2026-11-05: reported that morning, fell 16%, still showed the old EPS, and was
# bought; the next snapshot showed a loss). A new buy or top-up waits while the snapshot's
# earnings date is within JUST_REPORTED_DAYS back (or today) AND its trailing EPS (price / P/E)
# is within EPS_UNCHANGED_PCT of the last snapshot taken before the report. Narrower than the
# blackout removed 2026-10-28: it holds only until the new figures show, a day at most in
# the usual case. Exits, thesis checks and trims are untouched.
JUST_REPORTED_DAYS = 4           # covers a Thursday-evening report seen on Monday
EPS_UNCHANGED_PCT = 0.5

# --- guardrails ---------------------------------------------------------------------------
# These are refusals, not warnings. A plan that trips one is not written at all, because a
# guardrail that merely annotates a plan is a guardrail the executor will happily ignore.
# Eight, not four. A repriced exit is two orders -- cancel then place -- so the original
# four stopped on three repricings, which is one ordinary catch-up day: exactly what
# 2026-10-05 produced after the snapshot feed had been stale for a week. The ceiling is
# meant to catch a planner that has lost its mind, not a book doing three sensible things.
# Buys per run. Exits are not counted against it (2026-10-07): a fair-value sell on shares
# already held is the book's protection, and on the morning four buys filled at once their
# four new exits plus two tiny top-ups used six of eight orders and left nine slots empty.
# Ten from 2026-11-12 (the owner's call): a $2,500 deposit would have qualified nine top-ups
# at once, and eight left one waiting a day. Still a runaway guard: ten buys at most a slot
# plus 20% each.
MAX_ORDERS_PER_RUN = 10
# Sells and cancels per run: a cancel-and-replace per holding with room to spare. Its job
# is to stop a runaway, not to ration exits.
MAX_EXIT_ORDERS_PER_RUN = 50
# A top-up smaller than this share of a slot is skipped (adopted 2026-10-08, the analyst's
# suggestion). Each filled top-up means a cancel and a whole-position replacement exit on
# the next run, and on 2026-10-08 a $12 VISN top-up and a $33 HMY one cost four of those
# actions to add 2% and 7% of a slot.
MIN_TOPUP_PCT_OF_SLOT = 10.0
MAX_SNAPSHOT_AGE_DAYS = 5        # same ceiling the screener enforces
HALT_FILE = "HALT"               # its presence stops everything, no flag required

PLAN_VERSION = 1

# --- estimate cuts ---------------------------------------------------------------------------
# The quality gates read trailing figures, so a holding can fall while analysts cut it and the
# agent keeps topping it up. Price over forward P/E is the forward EPS consensus expects; down
# this far on the snapshot nearest 30 days back, the name gets no top-up and is flagged. It is
# never sold on this. A replay of 2026-09-09..10-30 (decided 2026-10-31) had 22 firings, the 12
# with a 10-snapshot result a median 9.4% behind peers; a price fall alone predicted nothing.
ESTIMATE_CUT_PCT = 10.0
ESTIMATE_LOOKBACK_DAYS = 30
ESTIMATE_LOOKBACK_TOLERANCE_DAYS = 5
# A price this far apart in a month is taken for a split or a bad print, not a cut.
ESTIMATE_PRICE_RATIO_RANGE = (0.55, 1.8)

# --- thesis breaks and replacements --------------------------------------------------------
BREAK_EXIT_DISCOUNT_PCT = 3.0    # sell limit this far under the close: bounded, likely to fill
# A replacement may not make any sector a fourth name. Was 2 until 2026-10-06: with the
# one-per-industry cap also in force, 2 per sector pushed the second replacement that day
# down to EVER at rank 49 while better names sat in Tech, Financial and Energy. The user
# cancelled EVER and raised the cap; the industry cap now carries the diversification.
# 4 since 2026-10-31, with 25 slots and $2,500 more: at 3 the new slots mostly stayed cash.
MAX_PER_SECTOR = 4
REBUY_COOLDOWN_DAYS = 30         # a name sold this recently is not bought back
# Sectors are too coarse to stop the book doubling up on one business: on 2026-10-06 it held
# two tankers (FRO, TNK) and two P&C insurers (HRTG, MCY), each pair inside the sector cap.
# A new name may not share an industry with anything held or pending.
MAX_PER_INDUSTRY = 1
# Finviz industries that carry the same risk under different labels. P&C insurers and
# reinsurers pay the same hurricane, so they count as one industry here. The six Finviz
# oil & gas industries were grouped the same way from 2026-10-06 and ungrouped by the owner
# on 2026-10-13: each now counts on its own, so E&P, midstream/tankers and refining can sit
# side by side, with the Energy sector cap as the limit. Replays on 2026-10-08/09 found
# the split about one slot fuller and within noise on return, with oil names correlating
# ~0.45 pairwise.
INDUSTRY_GROUPS = {
    "Insurance - Property & Casualty": "Insurance underwriting",
    "Insurance - Reinsurance": "Insurance underwriting",
    "Insurance - Diversified": "Insurance underwriting",
}
# A sector the book does not hold is preferred only when its candidate ranks in the screen's
# top 30. Without this the preference was absolute, and on 2026-10-05 it would have bought
# EVER at rank 68 over YALA at rank 10 because Technology was already held once. Below the
# line, diversification stops being worth the drop in quality and rank decides alone.
NEW_SECTOR_RANK_LIMIT = 30
# A new position must rank in the screen's top 100. With 20 slots and the sector and industry
# caps, the 2026-10-07 plan reached down to ranks 81-194 to fill ten empty slots. Below this
# line a slot stays cash until a better name comes into buy range. Top-ups of held names are
# not ranked and are unaffected.
NEW_POSITION_RANK_LIMIT = 100
# Emerging markets carry risks the screen cannot see and tend to fall together, so new positions
# are limited: one per sector and six in all (the owner's call: eight on 2026-10-31, six on
# 2026-11-11 after South Korea and Taiwan came off the list). Holdings already
# over either limit are kept. Listed by country, MSCI-style; tax-haven domiciles count as
# developed because they say little about where the business is. South Korea and Taiwan were
# taken off on 2026-11-11 (the owner's call): FTSE Russell and S&P treat Korea as developed and
# FTSE ranks Taiwan advanced emerging; MSCI keeps both emerging mainly over market access, not
# the governance, currency and political risk these limits are for.
EM_COUNTRIES = frozenset({
    "Brazil", "Argentina", "Mexico", "Chile", "Colombia", "Peru", "Uruguay", "South Africa",
    "India", "Indonesia", "Philippines", "Vietnam", "Turkey", "Greece",
    "Kazakhstan", "United Arab Emirates", "Cyprus", "China", "Hong Kong"})
MAX_EM_PER_SECTOR = 1
MAX_EM_TOTAL = 6


def _today() -> str:
    return datetime.date.today().isoformat()


REF_NAMESPACE = uuid.UUID("6f2a3c4e-9b1d-5e7a-8c2f-0d4b6a8e1f30")   # fixed: keeps ids stable


def _ref_id(run_date: str, ticker: str, action: str, price) -> str:
    """A deterministic idempotency key, shaped as a UUID.

    The executor sends this to the broker as ref_id. Deriving it from the run rather than
    generating a random one means a retried execution cannot place the same order twice --
    the broker rejects the duplicate. Hand-written ref_ids collided on 2026-09-15 and placed
    nothing by luck rather than design. A name-based UUID (uuid5) since 2026-10-14, when the
    broker started rejecting anything else ("ref_id must be a UUID"); it was
    "<date>-<ticker>-<hash>" until then.
    """
    raw = "%s|%s|%s|%s" % (run_date, ticker, action, price)
    return str(uuid.uuid5(REF_NAMESPACE, raw))


# --- reading the broker payloads ----------------------------------------------------------
# Shapes are the Robinhood API's, the same ones portfolio_reconcile.py consumes, so the
# fetch phase writes one set of files that both modules read.

def positions_from(payload: dict) -> dict:
    out = {}
    for p in (payload.get("data") or payload).get("positions", []):
        qty = float(p.get("quantity") or 0)
        if qty <= 0:
            continue
        avg = p.get("average_buy_price")
        out[p["symbol"]] = {"shares": qty,
                            "avg_price": None if avg is None else float(avg)}
    return out


def open_orders_from(payload: dict) -> dict:
    """{ticker: [{id, side, shares, price}]} for orders still working at the broker."""
    live = ("new", "queued", "confirmed", "unconfirmed", "partially_filled")
    out = {}
    for o in (payload.get("data") or payload).get("orders", []):
        if o.get("state") not in live:
            continue
        out.setdefault(o["symbol"], []).append({
            "id": o.get("id"),
            "side": o.get("side"),
            "shares": float(o.get("quantity") or 0),
            "price": float(o["price"]) if o.get("price") else None,
            "time_in_force": o.get("time_in_force"),
        })
    return out


def account_from(payload: dict) -> dict:
    """Account value and SPENDABLE cash.

    Spendable is the lesser of cash and buying power, because they differ after a sale: on a
    cash account the proceeds count toward cash at once but are not spendable until they
    settle. Sizing a replacement off raw cash would plan a buy the broker refuses.
    """
    d = payload.get("data") or payload
    cash = float(d["cash"])
    bp = d.get("buying_power")
    if isinstance(bp, dict):
        bp = bp.get("buying_power")
    spendable = min(cash, float(bp)) if bp not in (None, "") else cash
    return {"total_value": float(d["total_value"]), "cash": cash, "spendable": spendable}


def recent_sales_from(payload, state: dict, run_date: str,
                      days: int = REBUY_COOLDOWN_DAYS) -> dict:
    """{ticker: date sold} for the AGENT's own sells within the cooldown window.

    The cooldown exists to stop the agent churning a name it just sold -- a thesis-break
    sale undone the day the data recovers. Nothing the user does starts one (decided
    2026-10-07): not a sale placed in the Robinhood app (placed_agent "user": GPOR, FRO,
    MCY), and not a pending buy they cancelled (EVER).

    The broker's filled orders are the record. The fetch reads them over the same 30 days
    as the cooldown, so they cover every sale that matters; the state file's closed_on is
    used only when no fill history was fetched at all, and then it cannot tell who sold or
    whether anything was sold, so it errs toward cooling down.
    """
    cutoff = (datetime.date.fromisoformat(run_date)
              - datetime.timedelta(days=days)).isoformat()
    out = {}
    if payload is None:
        for tkr, rec in (state or {}).items():
            when = rec.get("closed_on")
            if rec.get("status") == "closed" and when and when >= cutoff:
                out[tkr] = when
        return out
    for o in (payload.get("data") or payload).get("orders", []):
        if (o.get("side") != "sell" or o.get("state") != "filled"
                or o.get("placed_agent") == "user"):
            continue
        when = (o.get("last_transaction_at") or o.get("created_at") or "")[:10]
        if when and when >= cutoff:
            out[o["symbol"]] = max(when, out.get(o["symbol"], ""))
    return out


def broken_gates(row: dict) -> set:
    """The quality gates this row fails, by name. Mirrors universe_screen.thesis_break.

    Names rather than sentences, so two snapshots can be compared gate by gate: a break is
    confirmed only when the SAME gate fails twice, not when ROE glitches one day and debt
    the next.
    """
    if not row:
        return set()
    out = set()
    roe, de = row.get("roe_pct"), row.get("debt_eq")
    margin = row.get("profit_margin_pct")
    pe, fwd = row.get("pe"), row.get("forward_pe")
    if roe is not None and roe < us.MIN_ROE_PCT:
        out.add("roe")
    if de is not None and de > us.MAX_DEBT_EQ:
        out.add("debt")
    if margin is not None and margin < us.MIN_PROFIT_MARGIN_PCT:
        out.add("margin")
    if pe and pe > 0 and fwd and fwd > pe * us.MAX_FWD_PE_RATIO:
        out.add("forward_earnings")
    if row.get("price") and (pe is None or pe <= 0):
        out.add("earnings")
    return out


def industry_group(row: Optional[dict]) -> Optional[str]:
    """The industry a name counts against for the cap: Finviz's label, or its group."""
    ind = (row or {}).get("industry")
    return INDUSTRY_GROUPS.get(ind, ind) if ind else None


def rows_by_ticker(rows: list) -> dict:
    return {r["ticker"]: r for r in rows if r.get("ticker")}


# --- the decision ---------------------------------------------------------------------------

def _valuation(row: dict) -> Optional[dict]:
    return us.buy_below_price(row) if row else None


def _ranked_candidates(rows: list, asof: str) -> list:
    """The full screen -- every gate, tradability, then rank -- best first.

    The same path the screener uses, not a shortcut: a replacement is chosen from exactly
    the list a human would be shown, so the agent cannot buy something the screen rejects.
    """
    rows = [r for r in rows if not r.get("outside_universe")]
    screened = us.screen(rows, asof, enforce_freshness=False)["candidates"]
    return us.rank(us.apply_tradability(screened), us.sector_strength(rows))


def _run_length(fairs: list, exit_price: float) -> int:
    """How many snapshots in a row, newest first, have fair value far enough under the exit."""
    n = 0
    for f in fairs:
        if f > exit_price * (1 - REPRICE_LOWER_PCT / 100.0):
            break
        n += 1
    return n


def implied_trailing_eps(row: Optional[dict]) -> Optional[float]:
    if not row:
        return None
    price, pe = row.get("price"), row.get("pe")
    return price / pe if price and pe and pe > 0 else None


def stale_report(row: Optional[dict], asof: str, history: list) -> Optional[str]:
    """Why `row` is priced on figures from before its latest report, or None.

    `history` is [(asof, rows_by_ticker)] for earlier snapshots, newest first. The baseline
    is the newest one dated before the report day; without one there is no telling, so no
    hold.
    """
    if not row:
        return None
    dte = us.days_to_earnings(row.get("earnings_date"), asof)
    if dte is None or dte > 0 or dte < -JUST_REPORTED_DAYS:
        return None
    report = datetime.date.fromisoformat(asof) + datetime.timedelta(days=dte)
    base_asof, base = None, None
    for a, by in history:
        if a and datetime.date.fromisoformat(a) < report:
            base_asof, base = a, by.get(row["ticker"])
            break
    now, then = implied_trailing_eps(row), implied_trailing_eps(base)
    if not now or not then or abs(now / then - 1) * 100.0 >= EPS_UNCHANGED_PCT:
        return None
    return ("reported %s (%s) but trailing EPS %.2f is unchanged since %s: the screen has not "
            "posted the report yet" % (report.isoformat(), row.get("earnings_date"), now,
                                       base_asof))


def implied_forward_eps(row: Optional[dict]) -> Optional[float]:
    if not row:
        return None
    price, fwd = row.get("price"), row.get("forward_pe")
    return price / fwd if price and fwd and fwd > 0 else None


def estimate_change_pct(row: Optional[dict], base: Optional[dict]) -> Optional[float]:
    """Percent change in implied forward EPS since `base`; None when it cannot be trusted."""
    now, then = implied_forward_eps(row), implied_forward_eps(base)
    if not now or not then:
        return None
    low, high = ESTIMATE_PRICE_RATIO_RANGE
    if not low <= row["price"] / base["price"] <= high:
        return None
    return round((now / then - 1) * 100.0, 1)


def month_ago_date(dates: list, asof: str) -> Optional[str]:
    """The snapshot date nearest ESTIMATE_LOOKBACK_DAYS before asof, if one is close enough."""
    day, best, best_miss = datetime.date.fromisoformat(asof), None, None
    for d in sorted(dates):
        miss = abs((day - datetime.date.fromisoformat(d)).days - ESTIMATE_LOOKBACK_DAYS)
        if miss <= ESTIMATE_LOOKBACK_TOLERANCE_DAYS and (best is None or miss < best_miss):
            best, best_miss = d, miss
    return best


def em_blocked_by(row: dict, tickers, by_ticker: dict) -> Optional[str]:
    """Why these holdings keep `row` out under the emerging-market limits, or None."""
    if row.get("country") not in EM_COUNTRIES:
        return None
    em = [by_ticker[t] for t in tickers if (by_ticker.get(t) or {}).get("country") in EM_COUNTRIES]
    if len(em) >= MAX_EM_TOTAL:
        return "total"
    if sum(1 for r in em if r.get("sector") == row.get("sector")) >= MAX_EM_PER_SECTOR:
        return "sector"
    return None


def _buys(items: list) -> int:
    return sum(1 for i in items if i["action"] == "place_buy")


def _buy_cap_used(items: list, max_orders: int) -> str:
    """Why a buy waits: what this run's buys actually went to. New positions are placed
    first and top-ups go furthest-below-slot first, so either can fill the cap."""
    new = sum(1 for i in items if i["action"] == "place_buy" and i.get("new_position"))
    top = _buys(items) - new
    parts = []
    if new:
        parts.append("%d to new position%s" % (new, "" if new == 1 else "s"))
    if top:
        parts.append("%d to top-up%s further below %s slot" % (top, "" if top == 1 else "s",
                                                              "its" if top == 1 else "their"))
    return "this run's %d buys went %s." % (max_orders, " and ".join(parts))


def plan(rows: list, asof: str, state: dict, positions: dict, orders: dict,
         account: dict, *, run_date: Optional[str] = None,
         max_orders: int = MAX_ORDERS_PER_RUN, prior_rows: Optional[list] = None,
         prior_asof: Optional[str] = None, recent_sales: Optional[dict] = None,
         older_rows: Optional[list] = None, month_ago_rows: Optional[list] = None,
         month_ago_asof: Optional[str] = None, deals: Optional[dict] = None,
         older_asofs: Optional[list] = None) -> dict:
    """Return the plan. Pure: no file, no clock beyond run_date, no network.

    `refusals` is the important field. A non-empty refusals list means the plan MUST NOT be
    executed, however sensible its items look -- the executor checks it before anything else.
    """
    run_date = run_date or _today()
    refusals = []
    notes = []
    items = []
    topups = []                     # (ticker, row, valuation, room), sized after new positions

    age = (datetime.date.fromisoformat(run_date) - datetime.date.fromisoformat(asof)).days
    if age > MAX_SNAPSHOT_AGE_DAYS:
        refusals.append("snapshot %s is %d days old (ceiling %d): refusing to trade on it"
                        % (asof, age, MAX_SNAPSHOT_AGE_DAYS))
    if age < 0:
        refusals.append("snapshot %s is dated after the run date %s" % (asof, run_date))

    by_ticker = rows_by_ticker(rows)
    prior_by_ticker = rows_by_ticker(prior_rows or [])
    # Snapshots before the prior one, newest first: enough to confirm a lowered exit.
    older_by_ticker = [rows_by_ticker(r) for r in (older_rows or [])]
    # Dated snapshots, newest first, for the just-reported check (stale_report).
    report_history = ([(prior_asof, prior_by_ticker)] if prior_asof else []) + [
        (a, by) for a, by in zip(older_asofs or [], older_by_ticker)]
    report_held = []                # (ticker, why), new buys and top-ups waiting on a report
    month_ago_by_ticker = rows_by_ticker(month_ago_rows or [])
    if month_ago_rows is not None and not month_ago_rows:
        notes.append("Estimate-cut check skipped: no snapshot about %d days back."
                     % ESTIMATE_LOOKBACK_DAYS)
    slot = round(account["total_value"] * (1 - CASH_TARGET_PCT / 100.0) / SLOTS, 2)
    cash_available = max(0.0, account.get("spendable", account["cash"])
                         - account["total_value"] * CASH_TARGET_PCT / 100.0)
    # Only the agent's own sales cool a name down (recent_sales_from). A buy the user
    # cancelled is not blocked: on 2026-10-07 the user asked for EVER, cancelled the day
    # before, to be buyable again if it qualifies.
    recent_sales = dict(recent_sales or {})

    # The structured twin of the report's positions table. The report renders; the plan
    # carries the numbers, so a consumer that is not a human -- the notifier -- does not
    # have to parse markdown back into facts it could have been handed.
    book = []
    held = sorted(positions)
    for tkr in held:
        pos = positions[tkr]
        row = by_ticker.get(tkr)
        rec = state.get(tkr, {})
        val = _valuation(row)

        if row is None:
            book.append({"ticker": tkr, "shares": pos["shares"],
                         "avg_price": pos["avg_price"], "in_snapshot": False})
            notes.append("%s: not in the %s snapshot, so neither its exit nor a top-up was "
                         "checked. It is held and unmanaged today." % (tkr, asof))
            continue
        if val is None:
            # 2026-11-07: this used to skip the holding entirely, thesis checks included
            # (VISN after a loss). It is booked and checked; only the steps that need a fair
            # value -- exit reprice, top-up, trim -- are skipped, further down.
            book.append({
                "ticker": tkr, "shares": pos["shares"], "avg_price": pos["avg_price"],
                "sector": row.get("sector"), "industry": row.get("industry"),
                "industry_group": industry_group(row),
                "insider_own_pct": row.get("insider_own_pct"),
                "change_pct": row.get("change_pct"),
                "insider_trans_pct": row.get("insider_trans_pct"),
                "price": row.get("price"), "buy_below": None, "fair": None,
                "vs_buy_below_pct": None, "runway_pct": None,
                "pnl_pct": (round((row["price"] / pos["avg_price"] - 1) * 100.0, 1)
                            if pos["avg_price"] and row.get("price") else None),
                "target_total": effective_target(rec.get("target_total"), slot),
                "remaining": None, "actionable": False,
                "estimate_change_pct": None, "estimate_cut": False,
                "in_snapshot": True, "valued": False,
            })
        else:
            deployed_now = pos["shares"] * val["price"]
            tgt = effective_target(rec.get("target_total"), slot)
            estimate_change = estimate_change_pct(row, month_ago_by_ticker.get(tkr))
            estimate_cut = estimate_change is not None and estimate_change <= -ESTIMATE_CUT_PCT
            if estimate_cut:
                notes.append("%s: ESTIMATE CUT -- implied forward EPS down %.1f%% since %s. No "
                             "top-up while this holds; its exit stays." % (tkr, -estimate_change,
                                                                           month_ago_asof))
            book.append({
                "ticker": tkr, "shares": pos["shares"], "avg_price": pos["avg_price"],
                "sector": row.get("sector"), "industry": row.get("industry"),
                "industry_group": industry_group(row),
                # Report-only (2026-10-06): shown as tags, used by no rule.
                "insider_own_pct": row.get("insider_own_pct"),
                "change_pct": row.get("change_pct"),
                "insider_trans_pct": row.get("insider_trans_pct"),
                "price": val["price"], "buy_below": val["buy_below"],
                "fair": val["fair_price"],
                "vs_buy_below_pct": round((val["buy_below"] - val["price"])
                                          / val["buy_below"] * 100.0, 1),
                "runway_pct": round((val["fair_price"] / val["price"] - 1) * 100.0, 1),
                "pnl_pct": (round((val["price"] / pos["avg_price"] - 1) * 100.0, 1)
                            if pos["avg_price"] else None),
                "target_total": tgt,
                "remaining": (None if tgt is None
                              else max(0.0, round(float(tgt) - deployed_now, 2))),
                "actionable": val["actionable"],
                "estimate_change_pct": estimate_change,
                "estimate_cut": estimate_cut,
                "in_snapshot": True,
            })

        breaks = us.thesis_break(row)
        sells = [o for o in orders.get(tkr, []) if o["side"] == "sell"]
        buys = [o for o in orders.get(tkr, []) if o["side"] == "buy"]
        # Watch fields for the report (2026-11-11): what the notes say in prose, as data, so
        # the web page can badge a holding and list what is coming up without parsing text.
        entry = book[-1]
        entry["earnings_date"] = row.get("earnings_date")
        entry["days_to_earnings"] = us.days_to_earnings(row.get("earnings_date"), asof)
        entry["exit_price"] = sells[0]["price"] if len(sells) == 1 else None
        # A day sell still open means a rerun the same evening: it expires with tomorrow's
        # close, and the exit beside it covers the rest. Next evening's run sees what filled.
        if any(o.get("time_in_force") == "gfd" for o in sells):
            notes.append("%s: a day sell placed earlier is still open; nothing else planned "
                         "for it this run." % tkr)
            continue

        deal = (deals or {}).get(tkr)
        if deal and deal.get("offer"):
            # Under an agreed cash deal: one GTC exit just under the offer, no reprice, no
            # thesis check, no top-up or trim. The deal, not the fundamentals, sets the price.
            offer = float(deal["offer"])
            limit = round(offer * (1 - DEAL_DISCOUNT_PCT / 100.0), 2)
            standing = (len(sells) == 1 and sells[0]["price"] is not None
                        and abs(sells[0]["price"] - limit) < 0.005
                        and abs(sells[0]["shares"] - pos["shares"]) < 1e-9)
            if not standing:
                for o in sells:
                    items.append({"action": "cancel", "ticker": tkr, "order_id": o["id"],
                                  "rule": "clear the exit for the cash-deal exit"})
                items.append({
                    "action": "place_sell", "ticker": tkr, "shares": pos["shares"],
                    "limit_price": limit, "time_in_force": "gtc", "reason": "deal",
                    "rule": "CASH DEAL at %.2f%s: exit all %g shares at %.2f, %.1f%% under the "
                            "offer" % (offer, " (%s)" % deal["note"] if deal.get("note") else "",
                                       pos["shares"], limit, DEAL_DISCOUNT_PCT),
                    "ref_id": _ref_id(run_date, tkr, "deal", limit),
                })
            entry["deal_offer"] = offer
            notes.append("%s: under a cash deal at %.2f; exit held at %.2f, %.1f%% under the "
                         "offer. No reprice, thesis check, top-up or trim while deals.json "
                         "lists it." % (tkr, offer, limit, DEAL_DISCOUNT_PCT))
            continue

        today_gates = broken_gates(row)
        confirmed = today_gates & broken_gates(prior_by_ticker.get(tkr))
        if today_gates and not confirmed:
            entry["thesis_watch"] = sorted(today_gates)
            why = ("no earlier snapshot to compare" if not prior_by_ticker
                   else "%s did not fail on %s" % ("/".join(sorted(today_gates)), prior_asof))
            notes.append("%s: THESIS BREAK seen today -- %s. Not sold yet: %s. It sells if the "
                         "same gate fails on the next snapshot." % (tkr, "; ".join(breaks), why))
        if confirmed:
            entry["thesis_break"] = sorted(confirmed)
            # Sold, and nothing else is planned for this name today: no exit reprice and no
            # top-up of a business the rules just stopped believing in.
            limit = round(row["price"] * (1 - BREAK_EXIT_DISCOUNT_PCT / 100.0), 2)
            if len(sells) > 1:
                refusals.append("%s has %d open sell orders; the thesis-break exit will not "
                                "guess which to replace" % (tkr, len(sells)))
                continue
            for o in sells:
                items.append({"action": "cancel", "ticker": tkr, "order_id": o["id"],
                              "rule": "clear the fair-value exit before the thesis-break sale"})
            for o in buys:
                items.append({"action": "cancel", "ticker": tkr, "order_id": o["id"],
                              "rule": "THESIS BREAK confirmed: cancel the resting top-up"})
            items.append({
                "action": "place_sell", "ticker": tkr, "shares": pos["shares"],
                "limit_price": limit, "time_in_force": "gfd", "reason": "thesis_break",
                "rule": "THESIS BREAK confirmed on %s and %s (%s): sell the whole position, "
                        "day limit %.2f, %.0f%% under the %.2f close"
                        % (prior_asof, asof, "/".join(sorted(confirmed)), limit,
                           BREAK_EXIT_DISCOUNT_PCT, row["price"]),
                "ref_id": _ref_id(run_date, tkr, "break", limit),
            })
            continue

        if val is None:
            notes.append("%s: no usable P/E in the snapshot, so fair value is unknown. Thesis "
                         "checks ran; exit left alone, no top-up or trim." % tkr)
            continue

        fair = val["fair_price"]

        # 1. the exit
        if not sells:
            items.append({
                "action": "place_sell", "ticker": tkr, "shares": pos["shares"],
                "limit_price": round(fair, 2), "time_in_force": "gtc",
                "rule": "no open exit; sell the full position at fair value %.2f" % fair,
                "ref_id": _ref_id(run_date, tkr, "sell", round(fair, 2)),
            })
        else:
            cur = sells[0]
            if len(sells) > 1:
                refusals.append("%s has %d open sell orders; this module assumes one and will "
                                "not guess which to replace" % (tkr, len(sells)))
            elif cur["price"] is not None:
                delta_pct = (fair - cur["price"]) / cur["price"] * 100.0
                covers = abs(cur["shares"] - pos["shares"]) < 1e-9
                # Fair value on today's and the earlier snapshots, newest first, and whether
                # every one of the last REPRICE_LOWER_SNAPSHOTS sits far enough under the exit
                # to lower it. Recounted each run from the snapshots; nothing is stored.
                fairs = [fair]
                for by in [prior_by_ticker] + older_by_ticker:
                    v = _valuation(by.get(tkr)) if by.get(tkr) else None
                    if not v:
                        break
                    fairs.append(v["fair_price"])
                fairs = fairs[:REPRICE_LOWER_SNAPSHOTS]
                lower_ok = (len(fairs) == REPRICE_LOWER_SNAPSHOTS
                            and all(f <= cur["price"] * (1 - REPRICE_LOWER_PCT / 100.0)
                                    for f in fairs))
                if delta_pct <= -REPRICE_DROP_REPORT_PCT and not lower_ok:
                    entry["lower_count"] = _run_length(fairs, cur["price"])
                    entry["lower_needed"] = REPRICE_LOWER_SNAPSHOTS
                lower_note = ("%s: fair value fell to %.2f, %.1f%% below the standing exit at "
                              "%.2f. Lowered only once it is %.0f%% under on %d snapshots in a "
                              "row; %d so far."
                              % (tkr, fair, -delta_pct, cur["price"], REPRICE_LOWER_PCT,
                                 REPRICE_LOWER_SNAPSHOTS, _run_length(fairs, cur["price"])))
                if not covers:
                    # A top-up filled after the exit was placed (HRTG, 2026-10-07: the exit
                    # covered 11 of 12 shares), or the exit part-filled. Either way the exit
                    # should cover what is held now. Its price is kept or raised to fair
                    # value, or lowered when the 3-snapshot rule says so -- the same price
                    # rules as an exit that already covers the position (2026-11-10: BVN's
                    # resize skipped the lowering check and its count note).
                    if lower_ok:
                        price = round(max(fairs), 2)
                        how = ("lowered from %.2f, fair value %s on the last %d snapshots"
                               % (cur["price"], "/".join("%.2f" % f for f in fairs), len(fairs)))
                    else:
                        price = round(max(cur["price"], fair), 2)
                        how = None
                        if delta_pct <= -REPRICE_DROP_REPORT_PCT:
                            notes.append(lower_note)
                    items.append({
                        "action": "cancel", "ticker": tkr, "order_id": cur["id"],
                        "rule": "exit covers %g of %g shares held" % (cur["shares"],
                                                                     pos["shares"]),
                    })
                    items.append({
                        "action": "place_sell", "ticker": tkr, "shares": pos["shares"],
                        "limit_price": price, "time_in_force": "gtc",
                        "rule": "resize exit to all %g shares at %.2f%s"
                                % (pos["shares"], price, " (%s)" % how if how else ""),
                        "ref_id": _ref_id(run_date, tkr, "sell", price),
                    })
                elif delta_pct >= REPRICE_RAISE_PCT:
                    items.append({
                        "action": "cancel", "ticker": tkr, "order_id": cur["id"],
                        "rule": "exit at %.2f is %.1f%% below current fair value %.2f"
                                % (cur["price"], delta_pct, fair),
                    })
                    items.append({
                        "action": "place_sell", "ticker": tkr, "shares": pos["shares"],
                        "limit_price": round(fair, 2), "time_in_force": "gtc",
                        "rule": "reprice exit %.2f -> %.2f (fair value rose)"
                                % (cur["price"], fair),
                        "ref_id": _ref_id(run_date, tkr, "sell", round(fair, 2)),
                    })
                elif delta_pct <= -REPRICE_DROP_REPORT_PCT:
                    if lower_ok:
                        price = round(max(fairs), 2)
                        items.append({
                            "action": "cancel", "ticker": tkr, "order_id": cur["id"],
                            "rule": "exit at %.2f is above fair value on %d snapshots in a row"
                                    % (cur["price"], len(fairs)),
                        })
                        items.append({
                            "action": "place_sell", "ticker": tkr, "shares": pos["shares"],
                            "limit_price": price, "time_in_force": "gtc",
                            "rule": "lower exit %.2f -> %.2f (fair value %s on the last %d "
                                    "snapshots, each at least %.0f%% under the exit)"
                                    % (cur["price"], price,
                                       "/".join("%.2f" % f for f in fairs), len(fairs),
                                       REPRICE_LOWER_PCT),
                            "ref_id": _ref_id(run_date, tkr, "sell", price),
                        })
                    else:
                        notes.append(lower_note)

        # 1b. the trim, back to the slot. The exit holds every share at the broker, so a trim
        # is three orders: cancel the exit, sell the excess for the day, and put the exit on
        # the shares left. If the trim does not fill, tomorrow's exit is resized to cover it.
        over = trim_shares(pos["shares"], val["price"], slot)
        if over and not breaks:
            mine = [i for i in items if i["ticker"] == tkr]
            placed = [i for i in mine if i["action"] == "place_sell"]
            price = placed[-1]["limit_price"] if placed else (sells[0]["price"] if sells else None)
            if price is not None and price > val["price"]:
                for i in placed:
                    items.remove(i)
                if sells and not any(i["action"] == "cancel" for i in mine):
                    items.append({"action": "cancel", "ticker": tkr, "order_id": sells[0]["id"],
                                  "rule": "free the shares for a trim back to the slot"})
                limit = round(val["price"] * (1 - TRIM_DISCOUNT_PCT / 100.0), 2)
                items.append({
                    "action": "place_sell", "ticker": tkr, "shares": over,
                    "limit_price": limit, "time_in_force": "gfd", "reason": "trim",
                    "rule": "trim %d sh: holding is worth %.2f, %.0f%%+ over the %.2f slot; day "
                            "limit %.2f, %.0f%% under the %.2f close"
                            % (over, pos["shares"] * val["price"], TRIM_OVER_PCT, slot, limit,
                               TRIM_DISCOUNT_PCT, val["price"]),
                    "ref_id": _ref_id(run_date, tkr, "trim", limit),
                })
                items.append({
                    "action": "place_sell", "ticker": tkr, "shares": pos["shares"] - over,
                    "limit_price": price, "time_in_force": "gtc",
                    "rule": "resize exit to the %g shares left after the trim, at %.2f"
                            % (pos["shares"] - over, price),
                    "ref_id": _ref_id(run_date, tkr, "sell", price),
                })
                continue                  # over its slot: no top-up

        # 2. the top-up
        target = effective_target(rec.get("target_total"), slot)
        if target is None:
            notes.append("%s: no target_total in the state file, so no top-up was sized." % tkr)
            continue
        deployed = pos["shares"] * val["price"]
        remaining = max(0.0, round(float(target) - deployed, 2))
        if buys:
            # A top-up placed on an earlier run, still resting, for a name the rules would
            # not add to today: cancel it rather than let it fill (BVN, 2026-11-18). The
            # same flags that block a new top-up below -- a thesis gate failing today, or
            # an estimate cut.
            flag = ("THESIS BREAK seen today (%s)" % "; ".join(breaks) if breaks
                    else "ESTIMATE CUT %.1f%%" % estimate_change if estimate_cut else None)
            if flag:
                for o in buys:
                    items.append({"action": "cancel", "ticker": tkr, "order_id": o["id"],
                                  "rule": "%s: cancel the resting top-up" % flag})
                notes.append("%s: resting top-up cancelled -- %s." % (tkr, flag))
                continue
            notes.append("%s: an open buy order already reserves slot capital; no top-up "
                         "planned." % tkr)
            continue
        if not val["actionable"]:
            if remaining >= row["price"]:
                notes.append("%s: %.2f of slot room unused, but the price %.2f is above the "
                             "%.2f buy-below. Room stays parked."
                             % (tkr, remaining, row["price"], val["buy_below"]))
            continue
        if breaks:
            continue                      # never add to a name whose thesis just broke
        if estimate_cut:
            continue
        # The report hold only matters when there is room for a share: a full slot gets
        # no top-up anyway, and saying it "waits" on the report was misleading (YALA,
        # 2026-11-17). With no room it goes on to sizing, which notes the slot as full.
        why = stale_report(row, asof, report_history) if remaining >= row["price"] else None
        if why:
            entry["report_wait"] = True
            notes.append("%s: top-up waits -- %s." % (tkr, why))
            continue
        # Sized after new positions (below): a top-up tops up an existing slot, a new
        # position opens one, and when buys are capped the new slot does more.
        topups.append((tkr, row, val, remaining))

    # 3. empty slots, filled for diversification -- before top-ups, see above
    # A pending buy for a name not yet held already occupies a slot: it was chosen on an
    # earlier run and is waiting to fill. Counting it as empty would buy a second name for
    # the same slot every evening until the first one filled.
    # A name under an agreed cash deal is never a new buy: the offer caps the upside and
    # its deal exit sits under the offer, so a fill would be sold at a loss (DDI, 2026-12-14:
    # sold at the deal exit 16.01 on 12-11, bought back at 16.17 three days later). A buy
    # already resting for one is cancelled.
    for t in sorted(deals or {}):
        if t in positions:
            continue
        for o in orders.get(t) or []:
            if o["side"] == "buy":
                items.append({"action": "cancel", "ticker": t, "order_id": o["id"],
                              "rule": "under a cash deal (deals.json): no new position"})
    pending_new = sorted(t for t, lst in orders.items()
                         if t not in positions and t not in (deals or {})
                         and any(o["side"] == "buy" for o in lst))
    empty = SLOTS - len(positions) - len(pending_new)
    if empty > 0 and not refusals:
        sector_count, industry_count = {}, {}
        for t in list(positions) + pending_new:
            sec = (by_ticker.get(t) or {}).get("sector")
            if sec:
                sector_count[sec] = sector_count.get(sec, 0) + 1
            ind = industry_group(by_ticker.get(t))
            if ind:
                industry_count[ind] = industry_count.get(ind, 0) + 1
        try:
            ranked = _ranked_candidates(rows, asof)
        except ValueError as e:
            ranked = []
            notes.append("%d slot%s empty, but the screen refused: %s"
                         % (empty, "" if empty == 1 else "s", e))
        taken = set(positions) | set(pending_new)
        # New positions fill only the order room left after exits, sales and top-ups. With
        # many empty slots -- 10 after the 2026-10-07 deposit -- filling them all would push
        # the plan past the ceiling, and a plan over the ceiling is refused whole. Better
        # to buy what fits today and the rest on the next run.
        room = max(0, max_orders - _buys(items))
        filled = 0
        # A name whose one share costs more than a slot is passed over for the next, rather
        # than leaving the slot -- and every slot after it -- empty (2026-11-02, SNDK).
        passed = []
        while filled < min(empty, room):
            eligible = []
            for r in ranked:
                t, sec, ind = r["ticker"], r.get("sector"), industry_group(r)
                v = _valuation(r)
                if (t in taken or t in passed or t in recent_sales or t in (deals or {})
                        or not v or not v["actionable"]
                        or broken_gates(r) or not sec or not ind
                        or r["rank_position"] > NEW_POSITION_RANK_LIMIT
                        or sector_count.get(sec, 0) >= MAX_PER_SECTOR
                        or industry_count.get(ind, 0) >= MAX_PER_INDUSTRY
                        or em_blocked_by(r, taken, by_ticker)):
                    continue
                why = stale_report(r, asof, report_history)
                if why:
                    if t not in [h for h, _ in report_held]:
                        report_held.append((t, why))
                    continue
                eligible.append(r)
            if not eligible:
                skipped = [r["ticker"] for r in ranked[:5] if r["ticker"] in recent_sales]
                notes.append("SLOT EMPTY: no name in the screen's top %d passes the gates, sits "
                             "below buy-below, is in a sector with fewer than %d names and an "
                             "industry the book does not hold, fits the emerging-market limits "
                             "(%d per sector, %d in all), and was not sold in the last %d "
                             "days. The slot stays cash.%s"
                             % (NEW_POSITION_RANK_LIMIT, MAX_PER_SECTOR, MAX_EM_PER_SECTOR,
                                MAX_EM_TOTAL, REBUY_COOLDOWN_DAYS,
                                (" Cooling down: %s." % ", ".join(skipped)) if skipped else "")
                             + (" Passed over, one share more than a slot: %s."
                                % ", ".join(passed) if passed else ""))
                break
            # A sector the book does not hold wins -- if its name is in the screen's top
            # NEW_SECTOR_RANK_LIMIT. Otherwise the best-ranked eligible name wins outright.
            fresh = [r for r in eligible if sector_count.get(r["sector"], 0) == 0
                     and r["rank_position"] <= NEW_SECTOR_RANK_LIMIT]
            pick = min(fresh or eligible, key=lambda r: r["rank_position"])
            v = _valuation(pick)
            budget = min(slot, cash_available)
            shares = int(math.floor(budget / pick["price"])) if pick["price"] > 0 else 0
            if shares < 1 and pick["price"] > slot:
                notes.append("%s: one share at %.2f is more than a %.2f slot; passed over for "
                             "the next eligible name." % (pick["ticker"], pick["price"], slot))
                passed.append(pick["ticker"])
                continue
            if shares < 1:
                notes.append("SLOT EMPTY: %s is the pick, but spendable cash %.2f buys no whole "
                             "share at %.2f. Sale proceeds may still be settling."
                             % (pick["ticker"], cash_available, pick["price"]))
                break
            cost = round(shares * pick["price"], 2)
            cash_available -= cost
            held_secs = sector_count.get(pick["sector"], 0)
            sector_count[pick["sector"]] = held_secs + 1
            pick_ind = industry_group(pick)
            industry_count[pick_ind] = industry_count.get(pick_ind, 0) + 1
            taken.add(pick["ticker"])
            items.append({
                "action": "place_buy", "ticker": pick["ticker"], "shares": shares,
                "limit_price": round(pick["price"], 2), "time_in_force": "gtc",
                "new_position": True, "sector": pick["sector"],
                "industry": pick.get("industry"),
                "insider_trans_pct": pick.get("insider_trans_pct"),
                "target_total": slot,
                "rule": "NEW POSITION in an empty slot: %s, rank %d, %s sector (%s), %s, "
                        "%.1f%% below the %.2f buy-below; %d sh at the %s close %.2f = %.2f"
                        % (pick["ticker"], pick["rank_position"], pick["sector"],
                           "new to the book" if held_secs == 0
                           else "%d already held" % held_secs, pick.get("industry"),
                           (v["buy_below"] - pick["price"]) / v["buy_below"] * 100.0,
                           v["buy_below"], shares, asof, pick["price"], cost),
                "ref_id": _ref_id(run_date, pick["ticker"], "new", round(pick["price"], 2)),
            })
            filled += 1
        for t, why in report_held:
            notes.append("%s: would qualify as a new position, but waits -- %s." % (t, why))
        # Said only when the ceiling, not a lack of names, is what stopped the filling.
        if filled == room < empty:
            notes.append("%d slots empty; %d filled this run (order ceiling %d), the rest on "
                         "the next run." % (empty, filled, max_orders))

    # 4. top-ups, with whatever buy room and cash the new positions left: the holding furthest
    # below its slot first, in dollars, since cash often runs out before the list does
    for tkr, row, val, remaining in sorted(topups, key=lambda t: (-t[3], t[0])):
        budget = min(remaining, cash_available)
        shares = int(math.floor(budget / row["price"])) if row["price"] > 0 else 0
        if shares < 1:
            if remaining > 0:
                notes.append("%s: actionable, but %.2f of room buys no whole share at %.2f."
                             % (tkr, remaining, row["price"]))
            continue
        if shares * row["price"] < slot * MIN_TOPUP_PCT_OF_SLOT / 100.0:
            notes.append("%s: top-up of %d sh (%.2f) is under %.0f%% of a slot; skipped."
                         % (tkr, shares, shares * row["price"], MIN_TOPUP_PCT_OF_SLOT))
            continue
        if _buys(items) >= max_orders:
            notes.append("%s: top-up of %d sh deferred to the next run -- %s"
                         % (tkr, shares, _buy_cap_used(items, max_orders)))
            continue
        cost = round(shares * row["price"], 2)
        cash_available -= cost
        items.append({
            "action": "place_buy", "ticker": tkr, "shares": shares,
            "limit_price": round(row["price"], 2), "time_in_force": "gtc",
            "rule": "%d sh at the %s close %.2f, %.1f%% below the %.2f buy-below; fills "
                    "%.2f of %.2f slot room"
                    % (shares, asof, row["price"],
                       (val["buy_below"] - row["price"]) / val["buy_below"] * 100.0,
                       val["buy_below"], cost, remaining),
            "ref_id": _ref_id(run_date, tkr, "buy", round(row["price"], 2)),
        })

    if _buys(items) > max_orders:
        refusals.append("plan has %d buys, above the %d-buy ceiling for one run. Nothing "
                        "is executed; read the report." % (_buys(items), max_orders))
    exits = len(items) - _buys(items)
    if exits > MAX_EXIT_ORDERS_PER_RUN:
        refusals.append("plan has %d sells and cancels, above the %d ceiling for one run. "
                        "Nothing is executed; read the report."
                        % (exits, MAX_EXIT_ORDERS_PER_RUN))

    out = {
        "plan_version": PLAN_VERSION,
        "generated_for": run_date,
        "snapshot": asof,
        "snapshot_age_days": age,
        "account_value": account["total_value"],
        "cash": account["cash"],
        "slot": slot,
        "spendable": account.get("spendable", account["cash"]),
        # Buys already working at the broker when this plan was made -- placed on earlier
        # runs. For the report: the plan's own items are today's, these are the backlog.
        "open_buys": sorted(
            ({"ticker": t, "shares": o["shares"], "price": o["price"], "held": t in positions,
              "sector": (by_ticker.get(t) or {}).get("sector"),
              "earnings_date": (by_ticker.get(t) or {}).get("earnings_date"),
              "days_to_earnings": us.days_to_earnings(
                  (by_ticker.get(t) or {}).get("earnings_date"), asof)}
             for t, lst in orders.items() for o in lst if o["side"] == "buy"),
            key=lambda o: o["ticker"]),
        "items": items,
        "positions": sorted(book, key=lambda b: b["ticker"]),
        "notes": notes,
        "refusals": refusals,
    }
    out["plan_hash"] = plan_hash(out)
    return out


def plan_hash(p: dict) -> str:
    """Hash of the executable part of the plan.

    The executor recomputes this and refuses if it disagrees, so a plan edited between the
    decide and execute phases -- by anything, including a model -- cannot be acted on.
    """
    body = json.dumps({k: p[k] for k in ("plan_version", "generated_for", "snapshot", "items")},
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


# --- the report -----------------------------------------------------------------------------

def report(p: dict, positions: dict, rows: list) -> str:
    by_ticker = rows_by_ticker(rows)
    L = ["# Value book -- %s" % p["generated_for"], ""]
    L.append("Snapshot %s (%d day%s old). Account %.2f, cash %.2f, slot %.2f."
             % (p["snapshot"], p["snapshot_age_days"],
                "" if p["snapshot_age_days"] == 1 else "s",
                p["account_value"], p["cash"], p["slot"]))
    L.append("")

    if p["refusals"]:
        L += ["## REFUSED -- nothing will be executed", ""]
        L += ["- %s" % r for r in p["refusals"]] + [""]

    L += ["## Plan (%d item%s)" % (len(p["items"]), "" if len(p["items"]) == 1 else "s"), ""]
    if not p["items"]:
        L.append("Nothing to do. The exits are at fair value and no held name is both below "
                 "its buy-below price and short of its target.")
    for it in p["items"]:
        if it["action"] == "cancel":
            L.append("- CANCEL %s order %s -- %s" % (it["ticker"], it["order_id"], it["rule"]))
        else:
            L.append("- %s %s %g sh @ %.2f %s -- %s"
                     % (it["action"].split("_")[1].upper(), it["ticker"], it["shares"],
                        it["limit_price"], it["time_in_force"].upper(), it["rule"]))
    L.append("")

    L += ["## Positions", ""]
    L.append("| ticker | sh | cost | price | buy-below | fair | vs buy-below | runway |")
    L.append("|---|---|---|---|---|---|---|---|")
    for tkr in sorted(positions):
        row = by_ticker.get(tkr)
        val = _valuation(row) if row else None
        pos = positions[tkr]
        if not val:
            L.append("| %s | %g | %s | %s | — | — | %s | — |"
                     % (tkr, pos["shares"],
                        "%.2f" % pos["avg_price"] if pos["avg_price"] else "—",
                        "%.2f" % row["price"] if row and row.get("price") else "—",
                        "no usable P/E" if row else "not in snapshot"))
            continue
        margin = (val["buy_below"] - val["price"]) / val["buy_below"] * 100.0
        L.append("| %s | %g | %.2f | %.2f | %.2f | %.2f | %+.1f%% | %+.1f%% |"
                 % (tkr, pos["shares"], pos["avg_price"] or 0, val["price"], val["buy_below"],
                    val["fair_price"], margin,
                    (val["fair_price"] / val["price"] - 1) * 100.0))
    L.append("")

    if p["notes"]:
        L += ["## Read these", ""] + ["- %s" % n for n in p["notes"]] + [""]
    return "\n".join(L)


# --- CLI --------------------------------------------------------------------------------------

def _load(path: str) -> dict:
    with open(path) as fh:
        return json.load(fh)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Decide the value book's orders; place nothing.")
    ap.add_argument("--positions", required=True, help="broker positions payload (JSON)")
    ap.add_argument("--orders", required=True, help="broker orders payload (JSON)")
    ap.add_argument("--portfolio", required=True, help="broker portfolio payload (JSON)")
    ap.add_argument("--state", default="state_value.json")
    ap.add_argument("--deals", default="deals.json",
                    help="{ticker: {offer, note}} for holdings under an agreed cash deal; "
                         "entered by the owner, optional")
    ap.add_argument("--snapshot", help="snapshot JSON (rows), for tests and one-off runs")
    ap.add_argument("--snapshot-dir",
                    help="directory of universe_*.json.gz captures; the newest is used. "
                         "One of --snapshot or --snapshot-dir is required.")
    ap.add_argument("--asof", help="snapshot date when --snapshot is given")
    ap.add_argument("--fills", help="broker filled-orders payload (JSON), for the re-buy "
                                     "cooldown")
    ap.add_argument("--run-date", help="override today, for tests and backfills")
    ap.add_argument("--plan-out", help="write the plan JSON here")
    ap.add_argument("--report-out", help="write the report markdown here")
    ap.add_argument("--max-orders", type=int, default=MAX_ORDERS_PER_RUN)
    a = ap.parse_args(argv)
    if not a.snapshot and not a.snapshot_dir:
        # The n8n table this used to fall back to stopped on 2026-09-29 and its key is gone.
        ap.error("pass --snapshot-dir (the daily run's) or --snapshot")

    if os.path.exists(HALT_FILE):
        print("%s present: refusing to plan anything." % HALT_FILE, file=sys.stderr)
        return 2

    if a.snapshot:
        rows = _load(a.snapshot)
        rows = rows if isinstance(rows, list) else rows["rows"]
        asof = a.asof or (rows[0].get("asof") if rows else None)
        if not asof:
            print("--snapshot given without --asof and the rows carry none", file=sys.stderr)
            return 2
    prior_asof, prior_rows, older_rows, older_asofs = None, None, [], []
    month_ago_asof, month_ago_rows = None, None
    if a.snapshot_dir:
        import glob
        import universe_source
        paths = sorted(glob.glob(os.path.join(a.snapshot_dir, "universe_*.json.gz")))
        if not paths:
            print("no universe_*.json.gz in %s: nothing to plan from" % a.snapshot_dir,
                  file=sys.stderr)
            return 2
        asof, rows = universe_source.load_local(paths[-1])
        # The snapshot before it, so a thesis break can be confirmed on two days rather than
        # sold on one. None on the first capture, which means a break waits a day.
        if len(paths) > 1:
            prior_asof, prior_rows = universe_source.load_local(paths[-2])
        # And the ones before it, so a lowered exit can be confirmed over three snapshots.
        older = [universe_source.load_local(p)
                 for p in reversed(paths[-REPRICE_LOWER_SNAPSHOTS:-2])]
        older_rows = [r for _, r in older]
        older_asofs = [a for a, _ in older]
        dated = {os.path.basename(p)[len("universe_"):-len(".json.gz")]: p for p in paths}
        month_ago_asof = month_ago_date(list(dated), asof)
        month_ago_rows = (universe_source.load_local(dated[month_ago_asof])[1]
                          if month_ago_asof else [])

    state = _load(a.state)
    run_date = a.run_date or _today()
    sales = recent_sales_from(_load(a.fills) if a.fills and os.path.exists(a.fills) else None,
                              state, run_date)
    p = plan(rows, asof, state, positions_from(_load(a.positions)),
             open_orders_from(_load(a.orders)), account_from(_load(a.portfolio)),
             run_date=run_date, max_orders=a.max_orders, prior_rows=prior_rows,
             prior_asof=prior_asof, recent_sales=sales, older_rows=older_rows,
             older_asofs=older_asofs,
             month_ago_rows=month_ago_rows, month_ago_asof=month_ago_asof,
             deals=_load(a.deals) if a.deals and os.path.exists(a.deals) else None)
    rep = report(p, positions_from(_load(a.positions)), rows)

    if a.plan_out:
        with open(a.plan_out, "w") as fh:
            json.dump(p, fh, indent=1, sort_keys=True)
            fh.write("\n")
    if a.report_out:
        with open(a.report_out, "w") as fh:
            fh.write(rep)
    print(rep)
    return 1 if p["refusals"] else 0


if __name__ == "__main__":
    sys.exit(main())
