#!/usr/bin/env python3
"""The analyst's briefing: everything the agent knows today, in one small JSON document.

The analyst (agent_analyst.py) reads only this. It has no tools, so whatever it is not
given here it cannot know -- which is the point: every number it quotes can be traced to a
field below, and the bundle is saved next to its output so a claim can be checked.

THE RULES SECTION IS BUILT FROM THE CODE. It reads the planner's and screener's constants
at run time instead of describing them in prose, so a rule changed in agent_value.py is a
rule changed in the briefing the same evening. A hand-written description would drift.

Kept small on purpose (tens of KB): fundamentals for held and candidate names only, the
last few headlines, summaries rather than raw ledgers.
"""

import argparse
import datetime
import glob
import json
import os
import sys

import agent_earnings
import agent_value as av
import universe_screen as us
import universe_source as src

HOLDING_FIELDS = ("price", "change_pct", "pe", "forward_pe", "roe_pct", "debt_eq",
                  "profit_margin_pct", "roic_pct", "sma200_pct", "high_52w_pct", "low_52w_pct",
                  "rsi", "beta", "atr", "volatility_w_pct", "earnings_date",
                  "insider_own_pct", "insider_trans_pct", "market_cap", "avg_volume",
                  "ev_ebitda", "outside_universe", "country")
WATCH_FIELDS = ("exit_price", "days_to_earnings", "lower_count", "lower_needed",
                "thesis_watch", "thesis_break", "deal_offer", "report_wait")
DELTA_FIELDS = ("pe", "forward_pe", "roe_pct", "debt_eq", "profit_margin_pct")
CANDIDATES = 100               # the same pool the agent buys from (decided 2026-10-09)
# Finviz keeps showing the last report ("Jul 29/a") until the next date is posted. A report
# date this far back usually means the next one is near and not on Finviz yet (TNK,
# 2026-10-28: "Jul 29/a" while its news said Nov 11). Report-only; no rule reads it.
EARNINGS_STALE_DAYS = 75


def earnings_date_note(row: dict, asof: str):
    """A warning when the snapshot's earnings date is probably last quarter's, else None."""
    dte = us.days_to_earnings((row or {}).get("earnings_date"), asof) if asof else None
    if dte is None or dte >= -EARNINGS_STALE_DAYS:
        return None
    return ("earnings date %s is %d days back: probably the last report, with the next not "
            "posted on Finviz yet" % (row.get("earnings_date"), -dte))


FILING_EXCERPT_DAYS = 7     # older filings keep their facts; their excerpts are left out


def filing_for_brief(f: dict, day: str) -> dict:
    """One deal filing as the analyst sees it: what EDGAR lists, what the filing says (facts
    found by pattern), and -- for the last week's filings -- a short excerpt of its text."""
    import agent_filings as af
    out = {k: f[k] for k in ("form", "date", "accession") if k in f}
    out["meaning"] = af.DEAL_FORMS.get(f.get("form"))
    rd = f.get("read")
    if not rd:
        out["says"] = "not read yet"
        return out
    out["facts_found"] = rd.get("facts") or {}
    recent = (datetime.date.fromisoformat(day)
              - datetime.date.fromisoformat(f["date"])).days <= FILING_EXCERPT_DAYS
    if recent:
        out["excerpt"] = rd.get("excerpt") or ""
        out["exhibits"] = rd.get("exhibits") or []
    return out


def af_red_days() -> int:
    import agent_filings as af
    return af.RED_FLAG_DAYS


def rules() -> dict:
    """The agent's rules, read from the constants that enforce them."""
    return {
        "universe": "Finviz US stocks, market cap >= $%.0fM, avg volume >= %dK; excludes %s "
                    "and %s" % (us.MIN_MKT_CAP / 1e6, us.MIN_AVG_VOL / 1e3,
                                sorted(us.EXCLUDED_COUNTRIES), sorted(us.EXCLUDED_TICKERS)),
        "held_outside_universe": "a held or pending name that falls outside the universe (e.g. "
                                 "under the market-cap floor) is still fetched by ticker each day "
                                 "and marked outside_universe: its exit, thesis checks and "
                                 "top-ups keep running, as for a holding over a sector or EM "
                                 "cap, but the rank, the sector score and the candidates never "
                                 "include it, so once sold it is never bought back as a new "
                                 "position while outside (since 2026-10-20)",
        "quality_gates": {"pe_between": [us.MIN_PE, us.MAX_PE],
                          "forward_pe_max_x_trailing": us.MAX_FWD_PE_RATIO,
                          "debt_to_equity_max": us.MAX_DEBT_EQ,
                          "roe_min_pct": us.MIN_ROE_PCT,
                          "profit_margin_min_pct": us.MIN_PROFIT_MARGIN_PCT},
        "earnings": "no earnings blackout: names are bought, topped up and held through "
                    "reports (the old +/- 3 day blackout on new positions was removed "
                    "2026-10-28); a new buy or top-up waits while the report is today or up "
                    "to %d days back and trailing EPS still matches the last snapshot before "
                    "it, i.e. Finviz has not posted the quarter yet (since 2026-11-11)"
                    % av.JUST_REPORTED_DAYS,
        "ranking": "Magic Formula rank-sum (earnings yield rank + ROIC rank) plus sector trend; "
                   "rank_position 1 is best",
        "valuation": "fair = min(trailing EPS, forward EPS) x %.1f; buy_below = fair x (1 - "
                     "%.0f%%)" % (us.TARGET_PE, us.MARGIN_OF_SAFETY_PCT),
        "book": {"slots": av.SLOTS, "cash_target_pct": av.CASH_TARGET_PCT,
                 "slot_size": "(account value less the cash target) / slots, whole shares",
                 "max_per_sector": av.MAX_PER_SECTOR,
                 "max_per_industry": av.MAX_PER_INDUSTRY,
                 "industry_groups": av.INDUSTRY_GROUPS,
                 "max_em_per_sector": av.MAX_EM_PER_SECTOR,
                 "max_em_total": av.MAX_EM_TOTAL,
                 "em_countries": sorted(av.EM_COUNTRIES),
                 "em_limits_note": "new positions only; holdings over a limit are kept and "
                                   "still topped up",
                 "new_position_rank_limit": av.NEW_POSITION_RANK_LIMIT,
                 "prefer_unheld_sector_within_rank": av.NEW_SECTOR_RANK_LIMIT,
                 "rebuy_cooldown_days": av.REBUY_COOLDOWN_DAYS,
                 "rebuy_cooldown_applies_to": "the agent's own sales only; sales the owner "
                                              "places in the app and buys the owner cancels "
                                              "start no cooldown",
                 "max_buy_orders_per_run": av.MAX_ORDERS_PER_RUN,
                 "max_sell_and_cancel_orders_per_run": av.MAX_EXIT_ORDERS_PER_RUN,
                 "order_caps_note": "the %d-order cap counts BUYS only (new positions first, "
                                    "then top-ups); exits, resizes and cancels never use it"
                                    % av.MAX_ORDERS_PER_RUN,
                 "min_topup_pct_of_slot": av.MIN_TOPUP_PCT_OF_SLOT},
        "entries": "new position: GTC limit at the snapshot close when price <= buy_below, all "
                   "gates pass, rank within the limit and the caps allow it. Top-up: a held name "
                   "below buy_below is bought up to its slot, measured at today's price, in "
                   "whole shares, unless that buy is under min_topup_pct_of_slot of a slot. "
                   "When cash is short, the holding furthest below its slot in dollars goes "
                   "first; one whose single share costs more than the cash left is passed over "
                   "for the next.",
        "exits": {"cash_deal": "a holding the owner lists in deals.json (agreed cash tender or "
                               "merger) gets one GTC exit %.1f%% under the offer instead of the "
                               "fair-value exit, and no reprice, thesis check, top-up or trim "
                               "(since 2026-11-10)" % av.DEAL_DISCOUNT_PCT,
                  "fair_value": "every holding carries a GTC limit sell at current fair value; "
                                "it is raised at once when fair value rises (moves under %.0f%% "
                                "ignored) and lowered only when fair value is at least %.0f%% "
                                "under it on %d snapshots in a row, to the highest of those "
                                "fair values -- even when that sells at once"
                                % (av.REPRICE_RAISE_PCT, av.REPRICE_LOWER_PCT,
                                   av.REPRICE_LOWER_SNAPSHOTS),
                  "thesis_break": "if the same quality gate (%s) fails on two consecutive "
                                  "snapshots, sell with a day limit %.0f%% under the close"
                                  % (", ".join(us.THESIS_GATES), av.BREAK_EXIT_DISCOUNT_PCT),
                  "trim": "a holding worth at least %.0f%% over its slot is trimmed back to it "
                          "with a day limit %.0f%% under the close, and its exit resized to the "
                          "rest; an unfilled trim expires and is reconsidered next run"
                          % (av.TRIM_OVER_PCT, av.TRIM_DISCOUNT_PCT)},
        "caps_apply_to_new_buys_only": "sector, industry and rank limits gate new positions; "
                                       "holdings bought before a cap existed are kept, not sold",
        "target_total": "equal weight by current value since 2026-10-31: every holding's target "
                        "is the current slot, (account value less the %.0f%% cash target) / "
                        "slots, whatever it was bought with; no buy spends into the cash target"
                        % av.CASH_TARGET_PCT,
        "no_stop_losses": True,
        "estimate_cut": "a holding whose implied forward EPS (price / forward P/E) is down %.0f%% "
                        "or more against the snapshot about %d days back gets no top-up and is "
                        "flagged; its exit stays and it is never sold on this"
                        % (av.ESTIMATE_CUT_PCT, av.ESTIMATE_LOOKBACK_DAYS),
        "report_only_data": "insider tags and news flags are shown but used by no rule; "
                            "backtests on 2026-10-06/07 found no edge in either",
        "cadence": "one run per weekday at 17:30 ET: capture, fetch, decide, execute, news, "
                   "SEC deal filings, put lines, earnings calendar, analyst, report, notify",
        "deal_filings": "report-only: SEC tender/merger/going-private forms for the book's "
                        "names, each with what its text says (expiry, price, tendered, "
                        "extension, matched by pattern) and a recent excerpt; the owner "
                        "enters cash offers in deals.json",
        "red_flag_filings": "report-only: the plan's names with a filing in the last %d days "
                            "that can mean cheap for a reason -- a late annual or quarterly "
                            "report, or an 8-K for a restatement, an auditor change, a delisting "
                            "notice or bankruptcy; no rule reads them (since 2026-12-02)"
                            % af_red_days(),
        "put_lines": "report-only since 2026-12-15: for each new name with a buy waiting, "
                     "the cash-secured put about 35 days out at the highest strike at or "
                     "below the buy price -- bid, ask, open interest, premium at the bid, "
                     "and collateral (strike x 100) in slots; no rule reads them and the "
                     "lab has no option prices to test them",
        "earnings_calendar": "report-only since 2026-12-24: Robinhood's report dates for the "
                             "plan's names, 7 days back to about 3 weeks ahead, with the "
                             "estimate, the actual EPS once out, and Finviz's date; no rule "
                             "reads it",
        "gap_breakdown": "report-only since 2026-12-23: the book's return since the first "
                         "saved plan split by sector, country and name, each part's share of "
                         "the gap to SPY and IWN, plus idle cash, dividends and price timing; "
                         "no rule reads it",
        "paper_spreads": "pretend put credit spreads (that put sold, the next strike down "
                         "bought) opened at the mids on each usable line, marked daily from "
                         "live quotes, closed at half the credit kept, a loss of twice the "
                         "credit, or 7 days to expiry; total risk capped at the cash above "
                         "the cash target; nothing is ever placed",
    }


def _gap(runs_dir: str, snapshot_dir: str, history: list) -> dict:
    """agent_gap's compact breakdown, or {}; never stops the briefing."""
    try:
        import agent_gap
        return agent_gap.brief(agent_gap.compute(runs_dir, snapshot_dir, history))
    except Exception:                       # noqa: BLE001 -- a report, not a decision
        return {}


def _snapshots(snapshot_dir: str, asof: str) -> tuple:
    paths = sorted(p for p in glob.glob(os.path.join(snapshot_dir, "universe_*.json.gz"))
                   if os.path.basename(p)[9:19] <= asof)
    now = src.load_local(paths[-1]) if paths else (asof, [])
    prior = src.load_local(paths[-2]) if len(paths) > 1 else (None, [])
    return now, prior


SECTOR_HISTORY = 10


def _ranked_sectors(strength: dict) -> list:
    return sorted(strength, key=lambda s: -strength[s]["median_sma200_pct"])


def sector_trend(rows: list, prior_rows: list) -> list:
    """The rank's sector dimension as the analyst should see it: each sector's median %
    above its 200-day average, the share of its names above it, and the change since the
    prior snapshot. Best first, as the rank orders them."""
    inside = lambda rs: [r for r in rs or [] if not r.get("outside_universe")]
    now, prev = us.sector_strength(inside(rows)), us.sector_strength(inside(prior_rows))
    prev_rank = {s: i + 1 for i, s in enumerate(_ranked_sectors(prev))}
    out = []
    for i, s in enumerate(_ranked_sectors(now)):
        v, p = now[s], prev.get(s)
        out.append({"rank": i + 1, "sector": s, "names": v["n"],
                    "median_vs_200d_pct": round(v["median_sma200_pct"], 2),
                    "share_above_200d_pct": round(v["breadth_pct"], 1),
                    "median_change_pts": round(v["median_sma200_pct"] - p["median_sma200_pct"], 2)
                    if p else None,
                    "share_change_pts": round(v["breadth_pct"] - p["breadth_pct"], 1)
                    if p else None,
                    "rank_prior": prev_rank.get(s)})
    return out


def sector_history(snapshot_dir: str, asof: str, n: int = SECTOR_HISTORY) -> dict:
    """{sector: [[date, median %, share above %], ...]} over the last n snapshots, oldest
    first -- for the weekly review, to see a turn building or fading."""
    paths = sorted(p for p in glob.glob(os.path.join(snapshot_dir, "universe_*.json.gz"))
                   if os.path.basename(p)[9:19] <= asof)[-n:]
    out = {}
    for p in paths:
        d, rows = src.load_local(p)
        for s, v in us.sector_strength([r for r in rows if not r.get("outside_universe")]).items():
            out.setdefault(s, []).append([d, round(v["median_sma200_pct"], 1),
                                          round(v["breadth_pct"])])
    return out


def screen_status(row: dict, asof: str, ranks: dict) -> str:
    """Where a held or pending name stands in the screen, and why if it is not ranked.

    On 2026-10-23 the analyst read PARR as "out of the top 100" and proposed selling on
    rank. PARR had dropped off the list only because its P/E fell under the screen's floor
    of 5 -- it got cheaper. The reason is stated here so "unranked" is never a guess.
    """
    if not row:
        return "not in the snapshot"
    t = row.get("ticker")
    if row.get("outside_universe"):
        return "outside the universe (held name fetched by ticker); never ranked"
    if t in ranks:
        return "rank #%d" % ranks[t]
    pe, fwd = row.get("pe"), row.get("forward_pe")
    checks = [
        (None in (pe, row.get("debt_eq"), row.get("roe_pct"), row.get("profit_margin_pct"),
                  row.get("market_cap")), "a gating field is missing"),
        (pe is not None and pe < us.MIN_PE, "P/E %s under the %g floor" % (pe, us.MIN_PE)),
        (pe is not None and pe > us.MAX_PE, "P/E %s over the %g ceiling" % (pe, us.MAX_PE)),
        (fwd is None and not us.ALLOW_MISSING_FORWARD_PE, "no forward P/E"),
        (fwd is not None and pe and fwd > pe * us.MAX_FWD_PE_RATIO,
         "forward P/E %s over %gx trailing" % (fwd, us.MAX_FWD_PE_RATIO)),
        ((row.get("debt_eq") or 0) > us.MAX_DEBT_EQ, "debt/equity over %g" % us.MAX_DEBT_EQ),
        ((row.get("roe_pct") or 0) < us.MIN_ROE_PCT, "ROE under %g%%" % us.MIN_ROE_PCT),
        ((row.get("profit_margin_pct") or 0) < us.MIN_PROFIT_MARGIN_PCT,
         "profit margin under %g%%" % us.MIN_PROFIT_MARGIN_PCT),
        ((row.get("market_cap") or 0) < us.MIN_MKT_CAP, "market cap under the floor"),
        (row.get("avg_volume") is not None and row["avg_volume"] < us.MIN_AVG_VOL,
         "average volume under the floor"),
    ]
    for hit, why in checks:
        if hit:
            return "unranked: " + why
    return "unranked: excluded by tradability (country or ticker list)"


def holdings(plan: dict, by: dict, prior_by: dict, asof: str = None,
             ranks: dict = None) -> list:
    out = []
    for b in plan.get("positions") or []:
        t = b["ticker"]
        row, old = by.get(t) or {}, prior_by.get(t) or {}
        h = {k: b.get(k) for k in ("ticker", "shares", "avg_price", "price", "buy_below", "fair",
                                    "runway_pct", "pnl_pct", "target_total", "remaining",
                                    "sector", "industry", "industry_group")}
        h.update(weight(b))
        h["snapshot"] = {k: row.get(k) for k in HOLDING_FIELDS}
        h["changed_since_prior_snapshot"] = {
            k: [old.get(k), row.get(k)] for k in DELTA_FIELDS
            if old.get(k) is not None and row.get(k) is not None and old.get(k) != row.get(k)}
        h["screen_status"] = screen_status(row, asof, ranks or {}) if asof else None
        h["earnings_date_note"] = earnings_date_note(row, asof)
        h["estimate_change_pct"] = b.get("estimate_change_pct")
        h["estimate_cut"] = b.get("estimate_cut")
        h["broken_gates_today"] = sorted(av.broken_gates(row))
        h["broken_gates_prior"] = sorted(av.broken_gates(old))
        # The planner's own record of where each rule stands (2026-11-11), so the analyst
        # reads the count instead of inferring it from whether a note was printed.
        h["rule_state"] = {k: b[k] for k in WATCH_FIELDS
                           if b.get(k) is not None and b.get(k) is not False}
        out.append(h)
    return out


def weight(b: dict) -> dict:
    """A holding against its equal-weight slot, worked out here so the analyst does not
    multiply 25 pairs of numbers (2026-12-09): value at today's price, that value as a %
    of the slot, and the value at which a trim starts."""
    try:
        value = float(b["shares"]) * float(b["price"])
        target = float(b["target_total"])
    except (KeyError, TypeError, ValueError):
        return {}
    if target <= 0:
        return {}
    return {"value": round(value, 2), "pct_of_slot": round(value / target * 100, 1),
            "trim_at_value": round(target * (1 + av.TRIM_OVER_PCT / 100), 2)}


def account(plan: dict) -> dict:
    """The plan's account numbers plus cash against the cash target (2026-12-09)."""
    out = {k: plan.get(k) for k in ("account_value", "cash", "spendable", "slot")}
    try:
        value, cash = float(out["account_value"]), float(out["cash"])
    except (TypeError, ValueError):
        return out
    if value > 0:
        target = value * av.CASH_TARGET_PCT / 100
        out.update(cash_pct=round(cash / value * 100, 1), cash_target=round(target, 2),
                   cash_over_target=round(cash - target, 2))
    return out


def pending_buys(plan: dict, by: dict, prior_by: dict, asof: str = None,
                 ranks: dict = None) -> list:
    """New names with a buy waiting to fill -- earlier runs' and today's -- in the same
    detail as holdings (2026-10-14: the analyst could not check PARR's or GPOR's EPS
    inputs because they were not held yet). Top-ups of held names are left out; their
    fundamentals are already under holdings."""
    held = {b["ticker"] for b in plan.get("positions") or []}
    waiting = [dict(o, placed="earlier run") for o in plan.get("open_buys") or []]
    waiting += [{"ticker": i["ticker"], "shares": i["shares"], "price": i["limit_price"],
                 "placed": "today"}
                for i in plan.get("items") or [] if i.get("action") == "place_buy"]
    out, seen = [], set()
    for o in waiting:
        t = o["ticker"]
        if t in held or t in seen:
            continue
        seen.add(t)
        row, old = by.get(t) or {}, prior_by.get(t) or {}
        v = av._valuation(row) if row else None
        out.append({
            "ticker": t, "shares": o.get("shares"), "limit_price": o.get("price"),
            "placed": o["placed"], "sector": row.get("sector"),
            "industry": row.get("industry"),
            "fair": round(v["fair_price"], 2) if v else None,
            "buy_below": round(v["buy_below"], 2) if v else None,
            "snapshot": {k: row.get(k) for k in HOLDING_FIELDS},
            "changed_since_prior_snapshot": {
                k: [old.get(k), row.get(k)] for k in DELTA_FIELDS
                if old.get(k) is not None and row.get(k) is not None and old.get(k) != row.get(k)},
            "broken_gates_today": sorted(av.broken_gates(row)) if row else [],
            "screen_status": screen_status(row, asof, ranks or {}) if asof else None,
            "earnings_date_note": earnings_date_note(row, asof),
        })
    return out


def candidates(rows: list, asof: str, plan: dict, recent_sales: dict, *,
               limit: int = CANDIDATES, prior_rows: list = None, prior_asof: str = None) -> list:
    """The screen's top names and, for each, why the agent did or did not buy it.

    Each carries `state` (held, buying, next, price, blocked) for the Top 100 page, the
    names holding the slot it is blocked by, and its rank on the prior snapshot when known.
    """
    try:
        ranked = av._ranked_candidates(rows, asof)
    except ValueError as e:
        return [{"error": str(e)}]
    prior = {}
    if prior_rows and prior_asof:
        try:
            prior = {r["ticker"]: r["rank_position"]
                     for r in av._ranked_candidates(prior_rows, prior_asof)}
        except ValueError:
            prior = {}
    by = {r["ticker"]: r for r in rows}
    held = {b["ticker"] for b in plan.get("positions") or []}
    pending = {o["ticker"] for o in plan.get("open_buys") or []}
    today = {i["ticker"] for i in plan.get("items") or [] if i.get("action") == "place_buy"}
    sec, ind = {}, {}
    for t in sorted(held | pending | today):
        r = by.get(t)
        if r:
            sec.setdefault(r.get("sector"), []).append(t)
            ind.setdefault(av.industry_group(r), []).append(t)
    book = held | pending | today
    em_book = sorted(x for x in book if (by.get(x) or {}).get("country") in av.EM_COUNTRIES)
    out = []
    for r in ranked[:limit]:
        t, v = r["ticker"], av._valuation(r)
        em = r.get("country") in av.EM_COUNTRIES
        blocked_by = []
        if t in held or t in pending or t in today:
            why, state = "held or being bought", "held" if t in held else "buying"
        elif not v or not v["actionable"]:
            why, state = "price above buy-below", "price"
        elif av.broken_gates(r):
            why, state = "fails gate: " + ",".join(sorted(av.broken_gates(r))), "blocked"
        elif r["rank_position"] > av.NEW_POSITION_RANK_LIMIT:
            why, state = "outside rank limit", "blocked"
        elif t in recent_sales:
            why, state = "rebuy cooldown", "blocked"
            blocked_by = ["sold %s" % recent_sales[t]]
        elif len(sec.get(r.get("sector"), [])) >= av.MAX_PER_SECTOR:
            why, state = "sector full", "blocked"
            blocked_by = sec[r.get("sector")]
        elif len(ind.get(av.industry_group(r), [])) >= av.MAX_PER_INDUSTRY:
            why, state = "industry held", "blocked"
            blocked_by = ind[av.industry_group(r)]
        elif av.em_blocked_by(r, held | pending | today, by):
            why, state = "emerging-market limit", "blocked"
            blocked_by = sorted(x for x in held | pending | today
                                if (by.get(x) or {}).get("country") in av.EM_COUNTRIES
                                and (av.em_blocked_by(r, held | pending | today, by) == "total"
                                     or by[x].get("sector") == r.get("sector")))
        elif r.get("price") and plan.get("slot") and r["price"] > plan["slot"]:
            why, state = "one share costs more than a slot", "blocked"
        else:
            why, state = "eligible (no slot, cash, or order room this run)", "next"
        out.append({"rank": r["rank_position"], "ticker": t, "sector": r.get("sector"),
                    "industry_group": av.industry_group(r), "price": r.get("price"),
                    "buy_below": v["buy_below"] if v else None,
                    "fair": v["fair_price"] if v else None, "status": why, "state": state,
                    "blocked_by": blocked_by, "prior_rank": prior.get(t),
                    "country": r.get("country"), "emerging_market": em,
                    # 2026-11-09: so the analyst can read whether the EM limits would block a
                    # name before the other checks get that far (SKHY behind VISN's sale).
                    "em_room": ({"em_held": len(em_book), "max_em_total": av.MAX_EM_TOTAL,
                                 "em_in_sector": [x for x in em_book
                                                  if by[x].get("sector") == r.get("sector")],
                                 "max_em_per_sector": av.MAX_EM_PER_SECTOR}
                                if em else None)})
    return out


def top_ranked(plan: dict, runs_dir: str, snapshot_dir: str, state_path: str,
               limit: int = 100) -> tuple:
    """(snapshot date, candidates) for the Top 100 page: the same reasons the analyst sees."""
    day = plan.get("generated_for") or datetime.date.today().isoformat()
    (asof, rows), (prior_asof, prior_rows) = _snapshots(snapshot_dir, plan.get("snapshot") or day)
    if not rows:
        return asof, []
    ledger = _ledger(runs_dir, day)
    recent = av.recent_sales_from({"data": {"orders": list(ledger.values())}},
                                  _read(state_path) or {}, day)
    return asof, candidates(rows, asof, plan, recent, limit=limit, prior_rows=prior_rows,
                            prior_asof=prior_asof)


def _ledger(runs_dir: str, day: str) -> dict:
    """The fills ledger with this run's own fills merged in, read-only.

    The report step writes today's fills into the ledger, but the briefing is built before
    it, so on 2026-11-03 the analyst saw no cooldown for EVER, sold that morning.
    """
    import agent_trades as at
    ledger = at.load_ledger(os.path.join(runs_dir, "fills_ledger.json"))
    for name in ("fills_%s.json" % day, "fills_%s-post.json" % day):
        for o in at._orders(_read(os.path.join(runs_dir, day, name))):
            if o.get("state", "filled") == "filled" and o.get("id"):
                ledger[o["id"]] = o
    return ledger


def _read(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return None


ANSWERS = "analyst_answers.jsonl"
ANSWERS_DAYS = 45


def owner_answers(runs_dir: str, day: str, days: int = ANSWERS_DAYS) -> list:
    """Answers to the analyst's questions, written to analyst_answers.jsonl when the owner
    answers them in chat (decided 2026-10-13): {"asked", "question", "answer", "answered"}.
    The last `days` of them, newest first."""
    cutoff = (datetime.date.fromisoformat(day) - datetime.timedelta(days=days)).isoformat()
    out = []
    try:
        with open(os.path.join(runs_dir, ANSWERS)) as fh:
            for line in fh:
                try:
                    a = json.loads(line)
                except ValueError:
                    continue
                if (a.get("answered") or a.get("asked") or "") >= cutoff:
                    out.append(a)
    except OSError:
        return []
    return sorted(out, key=lambda a: a.get("answered") or "", reverse=True)


def _memory(past: list, day: str, snapshot_dir: str, ledger: dict, tickers, weekly: bool) -> dict:
    """The analyst's longer memory (agent_memory). Never allowed to sink the briefing."""
    try:
        import agent_memory as am
        return {
            "ticker_history": am.ticker_history(past, sorted(tickers), day),
            "watch_scorecard": am.watch_scorecard(past, day, am.Prices(snapshot_dir),
                                                  list(ledger.values())),
            "older_notes_digest": am.digest(past, day,
                                            recent=10 if weekly else am.RECENT_WINDOW // 2),
        }
    except Exception as e:                  # noqa: BLE001
        return {"memory_error": str(e)[:200]}


def build(plan_path: str, runs_dir: str, snapshot_dir: str, state_path: str,
          weekly: bool = False, live: bool = False) -> dict:
    import agent_filings as af
    import agent_insider as ai
    import agent_news as an
    import agent_trades as at
    import agent_web as aw

    plan = _read(plan_path) or {}
    day = plan.get("generated_for") or datetime.date.today().isoformat()
    (asof, rows), (prior_asof, prior_rows) = _snapshots(snapshot_dir, plan.get("snapshot") or day)
    by, prior_by = {r["ticker"]: r for r in rows}, {r["ticker"]: r for r in prior_rows}
    ledger = _ledger(runs_dir, day)
    trades = at.closed_trades(ledger)
    state = _read(state_path) or {}
    recent_sales = av.recent_sales_from({"data": {"orders": list(ledger.values())}}, state, day)
    history = aw.load_history(os.path.join(runs_dir, "history.jsonl"))
    names = sorted({b["ticker"] for b in plan.get("positions") or []}
                   | {o["ticker"] for o in plan.get("open_buys") or []}
                   | {i["ticker"] for i in plan.get("items") or []})
    news_led = an.load_ledger(os.path.join(snapshot_dir, an.LEDGER))
    filings_led = af.load_ledger(os.path.join(snapshot_dir, af.LEDGER))
    deals = af.load_deals()
    ins_recent = ai.recent_buys(ai.load_ledger(os.path.join(snapshot_dir, ai.LEDGER)), day)
    notes_path = os.path.join(runs_dir, "analyst_notes.jsonl")
    past = []
    if os.path.exists(notes_path):
        with open(notes_path) as fh:
            for line in fh:
                try:
                    past.append(json.loads(line))
                except ValueError:
                    continue

    cands = (candidates(rows, asof, plan, recent_sales, prior_rows=prior_rows,
                        prior_asof=prior_asof) if rows else [])
    try:
        ranks = {r["ticker"]: r["rank_position"] for r in av._ranked_candidates(rows, asof)}
    except ValueError:
        ranks = {}

    # What happened between the last run and this one, which the history file will only
    # record after the report step -- the analyst runs before it. Without this, a deposit
    # read as an unexplained jump and that morning's fills as exits that went missing.
    prev = max((r for r in history if (r.get("date") or "") < day),
               key=lambda r: r["date"], default=None)
    run_fills = _read(os.path.join(runs_dir, day, "fills_%s.json" % day))
    since = {"previous_run": prev.get("date") if prev else None,
             "deposit_or_withdrawal": aw.detect_flow(prev, plan, run_fills) if prev else 0.0,
             "dividends_or_other_income": (aw.detect_income(prev, plan, run_fills)
                                           if prev else 0.0),
             "fills": []}
    for o in ((run_fills or {}).get("data") or run_fills or {}).get("orders") or []:
        when = (o.get("last_transaction_at") or o.get("created_at") or "")
        if prev and prev["date"] < when[:10] <= day:
            since["fills"].append({"ticker": o.get("symbol"), "side": o.get("side"),
                                   "shares": o.get("cumulative_quantity"),
                                   "price": o.get("average_price"), "when": when[:16],
                                   "placed_by": "owner" if o.get("placed_agent") == "user"
                                   else "agent"})

    # Today's row as the report step will record it, so the review runs to today and not
    # to the prior run (analyst, 2026-11-20: the Friday review could not set the week
    # against SPY and IWN). The benchmark closes come from the fetch step's file.
    if plan.get("generated_for") and not any(r.get("date") == day for r in history):
        bench = aw.bench_closes(_read(os.path.join(runs_dir, day, "benchmarks_%s.json" % day)),
                                day)
        history = history + [aw.history_row(plan, bench, since["deposit_or_withdrawal"],
                                            since["dividends_or_other_income"])]

    def news_for(t):
        s = an.summary(news_led, t, day)
        recent = [r for r in news_led.get(t, [])
                  if r["when"][:10] >= (datetime.date.fromisoformat(day)
                                        - datetime.timedelta(days=14)).isoformat()]
        return {"flags": s["flags"],
                "headlines": [{"when": r["when"], "headline": r["headline"],
                               "source": r["source"], "flags": r.get("flags", [])}
                              for r in recent[:4]]}

    return {
        "kind": "weekly" if weekly else "daily",
        "date": day, "mode": "live" if live else "dry run",
        "snapshot": asof, "prior_snapshot": prior_asof,
        "rules": rules(),
        "account": account(plan),
        "since_last_run": since,
        "today": {"orders": plan.get("items") or [], "refusals": plan.get("refusals") or [],
                  "notes": plan.get("notes") or [],
                  "buys_waiting_to_fill": plan.get("open_buys") or []},
        "holdings": holdings(plan, by, prior_by, asof, ranks),
        "pending_buys": pending_buys(plan, by, prior_by, asof, ranks),
        "candidates": cands,
        "sector_trend": sector_trend(rows, prior_rows) if rows else [],
        **({"sector_history": sector_history(snapshot_dir, asof)} if weekly and rows else {}),
        "recent_sales_cooldown": recent_sales,
        "performance": aw.performance(history) or {},
        "history": [{k: r.get(k) for k in ("date", "account_value", "cash", "equity",
                                           "unrealized", "fair_value", "flow", "bench",
                                           "reconstructed")}
                    for r in (history if weekly else history[-10:])],
        "closed_trades": {"summary_of_all": at.summary(trades),
                          ("all" if weekly else "latest_8"): trades if weekly else trades[-8:]},
        "insider": {t: dict(ins_recent[t], tag=ai.tag(t, ins_recent))
                    for t in names if t in ins_recent},
        "news": {t: news_for(t) for t in names},
        "deal_filings": {t: dict({"filings": [filing_for_brief(f, day)
                                              for f in af.recent(filings_led, t, day)],
                                  "in_deals_file": t in deals},
                                 **({"deal_list": deals[t]} if isinstance(deals.get(t), dict)
                                    else {}))
                         for t in names if af.recent(filings_led, t, day)},
        "red_flag_filings": {t: fs for t, fs in af.load_flags(snapshot_dir, day).items()
                             if t in names},
        "put_lines": (_read(os.path.join(runs_dir, day, "options_%s.json" % day)) or {})
                     .get("puts") or [],
        "paper_spreads": (_read(os.path.join(runs_dir, day, "options_%s.json" % day)) or {})
                         .get("paper_spreads"),
        "earnings_calendar": agent_earnings.load(runs_dir, day),
        "gap_breakdown": _gap(runs_dir, snapshot_dir, history),
        "runs": aw.recent_runs(runs_dir, 10 if weekly else 5),
        "rule_decisions": _read(os.path.join(runs_dir, "rule_decisions.json")) or [],
        "lab": lab(runs_dir, day),
        "owner_answers": owner_answers(runs_dir, day),
        **_memory(past, day, snapshot_dir, ledger,
                   set(names) | {c["ticker"] for c in cands if c.get("ticker")}, weekly),
        "analyst_memory": [{k: p.get(k) for k in ("date", "kind", "headline", "watch",
                                                   "rule_suggestions")}
                           for p in past[-(10 if weekly else 5):]],
    }


LAB_RESULT_DAYS = 10


def lab(runs_dir: str, day: str) -> dict:
    """The backtest lab: recent replay results, every replay run so far, and the options the
    analyst may request (lab_requests) with the live values and allowed ranges. All of it
    daily since 2026-12-08, when the analyst could ask on any day, not only Fridays."""
    try:
        import agent_replay as ar
    except Exception:                       # noqa: BLE001 -- the briefing matters more
        return {}
    lab_dir = os.path.join(runs_dir, "lab")
    since = (datetime.date.fromisoformat(day)
             - datetime.timedelta(days=LAB_RESULT_DAYS)).isoformat()
    keys = ("id", "source", "label", "question", "change", "from", "to", "status", "verdict",
            "diff_pts", "live_return_pct", "variant_return_pct", "drawdown_diff_pts",
            "reason", "error", "finished", "asked")
    out = {"recent_results": [{k: e.get(k) for k in keys if e.get(k) is not None}
                              for e in ar.results_since(lab_dir, since)],
           "noise_pts": ar.NOISE_PTS}
    # Every finished replay, one short line each, so a result older than the recent
    # window is not forgotten and asked for again (2026-12-04).
    out["all_results"] = [
        {k: e.get(k) for k in ("finished", "source", "change", "from", "to", "verdict",
                               "diff_pts") if e.get(k) is not None}
        for e in ar.read_log(lab_dir) if e.get("status") == "done"]
    try:
        live = ar.live_settings()
    except Exception:                   # noqa: BLE001
        live = {}
    out["options"] = {
        "settings": {n: {"label": lab_, "live": live.get(n), "min": lo, "max": hi,
                         "whole_number": integer}
                     for n, (_m, _c, lo, hi, integer, lab_) in ar.SETTINGS.items()},
        **{k: ar.FORMULAS[k] for k in ar.FORMULA_LABELS},
        "max_requests_per_week": ar.MAX_ANALYST_PER_WEEK,
        "requests_left_this_week": max(
            0, ar.MAX_ANALYST_PER_WEEK - ar.analyst_used(lab_dir, day)),
        "snapshots": len(ar.snapshot_dates(lab_dir=lab_dir)),
        "start_cash": ar.START_CASH,
    }
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Print the analyst's briefing as JSON.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--runs-dir", default=os.path.expanduser("~/stock_agent_runs"))
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    ap.add_argument("--state", default="state_value.json")
    ap.add_argument("--weekly", action="store_true")
    a = ap.parse_args(argv)
    json.dump(build(a.plan, a.runs_dir, a.snapshot_dir, a.state, a.weekly), sys.stdout,
              indent=1, default=str)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
