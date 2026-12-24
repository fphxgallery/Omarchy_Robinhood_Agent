#!/usr/bin/env python3
"""The backtest lab: replay the live planner over saved snapshots with other settings.

Read-only by construction. It never writes a live setting, never reads the broker, and
never touches state_value.json. Each replay runs the real agent_value.plan() day by day
from an empty book, on fresh copies of agent_value and universe_screen whose constants
(and, for the formula choices, a function or two) are patched in memory. The live modules
are not modified, so a replay cannot leak into a run.

FILL MODEL, the same for the live settings and the variant so the comparison is fair even
where it is crude. Snapshots carry the close only. A buy limit fills on the next snapshot
whose close is within 1% above it; a sell limit fills on the next whose close is within 1%
below it, at the limit. A day order that does not fill expires. Cash settles at once.
Missing tickers keep their last price. Deals (deals.json) are not replayed.

NOISE. With ~75 snapshots, replays that differ by a point or less have been within noise
every time they were rerun with small changes, so a difference within NOISE_PTS is
reported as "within noise", not as better or worse.

THE QUEUE lives in ~/stock_agent_runs/lab/:
  queue/<id>.json     waiting requests (from the lab page or the analyst)
  results/<id>.json   one per finished replay, winners and losers alike
  log.jsonl           one line per finished, failed or blocked request
  cache/              the live-settings replay per date range and code version
  history_n8n.json.gz the 08-14..09-29 snapshots that exist nowhere else

  python3 agent_replay.py --run-queue        # run everything waiting
  python3 agent_replay.py --request '{...}'  # one replay, printed, nothing written
"""
import argparse
import datetime
import fcntl
import glob
import gzip
import hashlib
import json
import os
import statistics
import sys
import types
import uuid

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

LAB_DIR = os.path.expanduser("~/stock_agent_runs/lab")
SNAP_DIR = os.path.expanduser("~/stock_agent_snapshots")
HISTORY_FILE = "history_n8n.json.gz"
START_CASH = 12500.0
FILL_TOL = 0.01
NOISE_PTS = 1.0
MIN_SNAPSHOTS = 20
MAX_QUEUED = 6
MAX_ANALYST_PER_WEEK = 2
EV_EBITDA_FROM = "2026-10-15"     # the first capture with ev_ebitda
GRAHAM_MAX_GROWTH = 15.0          # cap on the PEG-implied growth in Graham's formula

# name: (module, constant, lowest, highest, integer, label)
SETTINGS = {
    "target_pe": ("us", "TARGET_PE", 6, 25, False, "Target P/E"),
    "margin_pct": ("us", "MARGIN_OF_SAFETY_PCT", 0, 60, False, "Margin of safety %"),
    "slots": ("av", "SLOTS", 5, 50, True, "Slots"),
    "max_per_sector": ("av", "MAX_PER_SECTOR", 1, 25, True, "Per sector"),
    "estimate_cut_pct": ("av", "ESTIMATE_CUT_PCT", 1, 50, False, "Estimate cut %"),
    "trim_over_pct": ("av", "TRIM_OVER_PCT", 5, 100, False, "Trim over %"),
    "cash_target_pct": ("av", "CASH_TARGET_PCT", 0, 50, False, "Cash target %"),
    "rank_limit": ("av", "NEW_POSITION_RANK_LIMIT", 10, 500, True, "Rank limit"),
}
FORMULAS = {
    "fair_value": {
        "min_eps_pe": "lower of trailing and forward EPS x target P/E (live)",
        "graham": "Graham: EPS x (8.5 + 2g), g = P/E / PEG capped at 0-15",
    },
    "ranking": {
        "mf_trend": "Magic Formula + sector trend (live)",
        "mf": "Magic Formula only",
        "ev_ebitda_trend": "EBITDA/EV + ROIC + sector trend",
    },
}
FORMULAS.update({
    # 2026-12-18: the two retests the lab could not run, added so the 2027-01-15 round can.
    "new_buys": {
        "live": "estimate cut blocks top-ups only (live)",
        "estimate_gate": "estimate cut also blocks new positions",
    },
    "reits": {
        "none": "equity REITs judged like everything else (live)",
        "track14": "REIT track: own gates and rank, fair value at 14x EV/EBITDA, at most 2",
        "track16": "REIT track: own gates and rank, fair value at 16x EV/EBITDA, at most 2",
    },
})
FORMULAS.update({
    # 2026-12-23: two ideas for the gap to SPY. Both only stop new positions; holdings, top-ups
    # and exits run as live. "trend" skips a name trading too far under its 200-day average
    # (Finviz sma200_pct): cheap names that keep falling are how value books lose. "quality"
    # is a Piotroski-style score from today's numbers -- the real F-score compares this year's
    # statements with last year's, which the snapshots do not carry -- one point each for
    # ROA >= 5%, EPS growing this year, current ratio >= 1.5, long-term debt/equity <= 0.5 and
    # operating margin >= 10%; a missing number counts as a pass (banks report no current
    # ratio), and a name below the bar is skipped.
    "trend": {
        "none": "no trend check (live)",
        "sma200_10": "skip new names more than 10% under their 200-day average",
        "sma200_20": "skip new names more than 20% under their 200-day average",
    },
    "quality": {
        "none": "no quality score (live)",
        "q4": "skip new names scoring under 4 of 5 quality checks",
        "q3": "skip new names scoring under 3 of 5 quality checks",
    },
})
LIVE_FORMULAS = {"fair_value": "min_eps_pe", "ranking": "mf_trend", "new_buys": "live",
                 "reits": "none", "trend": "none", "quality": "none"}
FORMULA_LABELS = {"fair_value": "Fair value", "ranking": "Ranking", "new_buys": "New buys",
                  "reits": "REITs", "trend": "Trend", "quality": "Quality"}
QUALITY_CHECKS = (("roa_pct", lambda v: v >= 5), ("eps_this_y_pct", lambda v: v > 0),
                  ("curr_ratio", lambda v: v >= 1.5), ("lt_debt_eq", lambda v: v <= 0.5),
                  ("oper_margin_pct", lambda v: v >= 10))


def quality_score(row: dict) -> int:
    """0-5: the quality checks a row passes; a missing number counts as a pass."""
    return sum(1 for f, ok in QUALITY_CHECKS if row.get(f) is None or ok(row[f]))
# Choices that read ev_ebitda, which the snapshots carry only from EV_EBITDA_FROM.
NEEDS_EV_EBITDA = {("ranking", "ev_ebitda_trend"), ("reits", "track14"), ("reits", "track16")}

# A rule_decisions entry whose rule text contains one of these blocks an analyst request
# that changes the matching option while it is declined, or tested with a retest date still
# ahead. The owner's lab requests are never blocked: the owner decides what to rerun.
DECISION_MATCH = {
    "target_pe": ("target_pe",),
    "margin_pct": ("margin_of_safety",),
    "rank_limit": ("new_position_rank_limit",),
    "max_per_sector": ("max_per_sector",),
    "estimate_cut_pct": ("estimate-cut",),
    "ranking:ev_ebitda_trend": ("EBITDA/EV",),
    "ranking:mf": ("sector trend score",),
    "new_buys:estimate_gate": ("estimate-cut flag also blocks new positions",),
    "reits:track14": ("REIT track",),
    "reits:track16": ("REIT track",),
    "trend:sma200_10": ("200-day",),
    "trend:sma200_20": ("200-day",),
    "quality:q4": ("quality score",),
    "quality:q3": ("quality score",),
}


# --- snapshots ---------------------------------------------------------------------------

def load_snapshots(snapshot_dir: str = None, lab_dir: str = LAB_DIR) -> list:
    """[(asof, rows)] oldest first: the n8n-era history, then the agent's own captures,
    which win where a date is in both."""
    snapshot_dir = snapshot_dir or SNAP_DIR
    import universe_source
    snaps = {}
    hist = os.path.join(lab_dir, HISTORY_FILE)
    if os.path.exists(hist):
        with gzip.open(hist, "rt") as fh:
            snaps.update(json.load(fh))
    for p in sorted(glob.glob(os.path.join(snapshot_dir, "universe_*.json.gz"))):
        asof, rows = universe_source.load_local(p)
        snaps[asof] = rows
    return sorted(snaps.items())


# --- the planner, patched ----------------------------------------------------------------

def _fresh(name: str, path: str, src: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__file__ = path
    sys.modules[name] = mod          # dataclasses and the like look themselves up here
    exec(compile(src, path, "exec"), mod.__dict__)
    return mod


def code_version() -> str:
    h = hashlib.sha256()
    for f in ("agent_value.py", "universe_screen.py", "agent_replay.py"):
        with open(os.path.join(REPO, f), "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()[:12]


def build_planner(settings: dict = None, formulas: dict = None, tag: str = "x"):
    """A fresh agent_value whose `us` is a fresh universe_screen, both with the overrides."""
    settings, formulas = settings or {}, dict(LIVE_FORMULAS, **(formulas or {}))
    us_path = os.path.join(REPO, "universe_screen.py")
    with open(us_path) as fh:
        us_src = fh.read()
    if formulas["ranking"] == "ev_ebitda_trend":
        old = 'r["earnings_yield"] = (1.0 / pe * 100.0) if pe else None'
        assert old in us_src, "universe_screen.rank changed; update the EV/EBITDA patch"
        us_src = us_src.replace(old, 'ev = r.get("ev_ebitda"); r["earnings_yield"] = '
                                     '(1.0 / ev * 100.0) if ev and ev > 0 else None')
    us = _fresh("lab_us_" + tag, us_path, us_src)
    av_path = os.path.join(REPO, "agent_value.py")
    with open(av_path) as fh:
        av_src = fh.read()
    new_gate = (formulas["new_buys"] == "estimate_gate" or formulas["trend"] != "none"
                or formulas["quality"] != "none")
    if new_gate:
        old = "or broken_gates(r) or not sec or not ind"
        assert av_src.count(old) == 1, "agent_value new-buy gates changed; update the patch"
        av_src = av_src.replace(old, "or broken_gates(r) or _lab_new_gate(r, month_ago_by_"
                                     "ticker.get(t)) or not sec or not ind")
    if formulas["reits"] != "none":
        assert av_src.count(REIT_OLD_CAP) == 1, "agent_value sector cap changed; update the patch"
        av_src = av_src.replace(REIT_OLD_CAP, REIT_NEW_CAP)
    av = _fresh("lab_av_" + tag, av_path, av_src)
    av.us = us
    if new_gate:
        sma_floor = {"sma200_10": -10.0, "sma200_20": -20.0}.get(formulas["trend"])
        min_quality = {"q4": 4, "q3": 3}.get(formulas["quality"])

        def _lab_new_gate(row, base):
            if formulas["new_buys"] == "estimate_gate":
                c = av.estimate_change_pct(row, base)
                if c is not None and c <= -av.ESTIMATE_CUT_PCT:
                    return True
            sma = row.get("sma200_pct")
            if sma_floor is not None and sma is not None and sma < sma_floor:
                return True
            return min_quality is not None and quality_score(row) < min_quality
        av._lab_new_gate = _lab_new_gate
    if formulas["reits"] != "none":
        _reit_track(us, av, float(formulas["reits"][5:]))
    for name, value in settings.items():
        mod, const = SETTINGS[name][0], SETTINGS[name][1]
        setattr(us if mod == "us" else av, const, value)
    if formulas["ranking"] == "mf":
        rank = us.rank
        us.rank = lambda candidates, strength=None: rank(candidates, None)
    if formulas["fair_value"] == "graham":
        us.buy_below_price = _graham(us)
    return av


# --- REIT track (ported from backtests/reit/reit.py, 2026-11-12) ----------------------------
# Equity REITs ("REIT - *" but Mortgage) skip the Magic Formula: gates EV/EBITDA 0-15, D/E
# <= 2, margin >= 0, the forward-P/E gate, cap and volume as live; ranked on EV/EBITDA + P/B
# within REITs and placed at the same percentile of the Magic Formula list; fair equity =
# target EV/EBITDA x EBITDA - debt, the live margin of safety; at most 2 Real Estate names.
REIT_EV_MAX, REIT_DE_MAX, REIT_MARGIN_MIN, REIT_MAX_HELD = 15.0, 2.0, 0.0, 2
REIT_OLD_CAP = "sector_count.get(sec, 0) >= MAX_PER_SECTOR"
REIT_NEW_CAP = ("sector_count.get(sec, 0) >= (%d if sec == 'Real Estate' else MAX_PER_SECTOR)"
                % REIT_MAX_HELD)


def is_reit(r) -> bool:
    ind = (r or {}).get("industry") or ""
    return ind.startswith("REIT - ") and ind != "REIT - Mortgage"


def _reit_track(us, av, target: float) -> None:
    o_screen, o_rank, o_bb, o_tb = us.screen, us.rank, us.buy_below_price, us.thesis_break
    o_bg = av.broken_gates

    def gate(r):
        ev, de, m = r.get("ev_ebitda"), r.get("debt_eq"), r.get("profit_margin_pct")
        pe, fwd, cap, vol = (r.get(k) for k in ("pe", "forward_pe", "market_cap", "avg_volume"))
        if None in (ev, de, m, cap) or not r.get("pb") or r["pb"] <= 0:
            return False
        if not (0 < ev <= REIT_EV_MAX) or de > REIT_DE_MAX or m < REIT_MARGIN_MIN:
            return False
        if pe and pe > 0 and fwd and fwd > pe * us.MAX_FWD_PE_RATIO:
            return False
        return cap >= us.MIN_MKT_CAP and (vol is None or vol >= us.MIN_AVG_VOL)

    def screen(rows, asof, enforce_freshness=True):
        out = o_screen([r for r in rows if not is_reit(r)], asof,
                       enforce_freshness=enforce_freshness)
        for r in rows:
            if is_reit(r) and r.get("ticker") and gate(r):
                row = dict(r)
                row["days_to_earnings"] = us.days_to_earnings(r.get("earnings_date"), asof)
                pe, fwd = r.get("pe"), r.get("forward_pe")
                row["fwd_pe_ratio"] = round(fwd / pe, 3) if pe and fwd else None
                row["reit_track"] = True
                out["candidates"].append(row)
        return out

    def rank(cands, strength=None):
        mf = o_rank([c for c in cands if not c.get("reit_track")], strength)
        reits = us.rank_sum([dict(c) for c in cands if c.get("reit_track")],
                            dims=[("ev_rank", lambda r: -r["ev_ebitda"], True, float("-inf")),
                                  ("pb_rank", lambda r: -r["pb"], True, float("-inf"))],
                            out_key="reit_rank", tiebreak=lambda r: r["ev_ebitda"])
        merged, n, m = list(mf), len(reits), len(mf)
        for k, r in enumerate(reits):
            merged.insert(min(len(merged), int(round(k / max(n, 1) * m)) + k), r)
        for i, r in enumerate(merged):
            r["rank_position"] = i + 1
        return merged

    def buy_below_price(row):
        if not is_reit(row):
            return o_bb(row)
        price, ev, cap, pb, de = (row.get(k) for k in ("price", "ev_ebitda", "market_cap",
                                                        "pb", "debt_eq"))
        if not price or not ev or ev <= 0 or not cap or not pb or pb <= 0 or de is None:
            return None
        debt = de * cap / pb
        fair_eq = target * (cap + debt) / ev - debt
        if fair_eq <= 0:
            return None
        fair = price * fair_eq / cap
        bb = fair * (1 - us.MARGIN_OF_SAFETY_PCT / 100.0)
        return {"price": round(price, 4), "fair_price": round(fair, 4),
                "buy_below": round(bb, 4), "target_ev_ebitda": target,
                "margin_of_safety_pct": us.MARGIN_OF_SAFETY_PCT,
                "discount_needed_pct": round((price - bb) / price * 100, 2),
                "actionable": price <= bb}

    def thesis_break(row):
        if not is_reit(row):
            return o_tb(row)
        return (list(o_tb(dict(row, roe_pct=None, debt_eq=None, profit_margin_pct=None)))
                + (["debt/equity above 2"] if (row.get("debt_eq") or 0) > REIT_DE_MAX else [])
                + (["negative margin"] if (row.get("profit_margin_pct") or 0) < REIT_MARGIN_MIN
                   else []))

    def broken_gates(row):
        if not is_reit(row):
            return o_bg(row)
        out = o_bg(dict(row, roe_pct=None, debt_eq=None, profit_margin_pct=None))
        if (row.get("debt_eq") or 0) > REIT_DE_MAX:
            out.add("debt")
        if (row.get("profit_margin_pct") or 0) < REIT_MARGIN_MIN:
            out.add("margin")
        return out

    us.screen, us.rank, us.buy_below_price, us.thesis_break = (screen, rank, buy_below_price,
                                                                 thesis_break)
    av.broken_gates = broken_gates


def _graham(us):
    base = us.buy_below_price

    def buy_below_price(row):
        v = base(row)
        if not v:
            return v
        pe, peg = row.get("pe"), row.get("peg")
        g = (pe / peg) if (pe and peg and peg > 0) else 0.0
        g = max(0.0, min(GRAHAM_MAX_GROWTH, g))
        mult = 8.5 + 2 * g
        fair = v["eps_used"] * mult
        buy = fair * (1.0 - us.MARGIN_OF_SAFETY_PCT / 100.0)
        v.update(target_pe=round(mult, 2), fair_price=round(fair, 4),
                 buy_below=round(buy, 4),
                 discount_needed_pct=round((v["price"] - buy) / v["price"] * 100.0, 2),
                 actionable=v["price"] <= buy)
        return v
    return buy_below_price


def live_settings() -> dict:
    av = build_planner(tag="live")
    return {n: getattr(av.us if m == "us" else av, c)
            for n, (m, c, *_rest) in SETTINGS.items()}


# --- the replay --------------------------------------------------------------------------

def _days(a: str, b: str) -> int:
    return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days


def replay(av, snaps: list, start_cash: float = START_CASH) -> dict:
    """Walk the snapshots, filling yesterday's orders on today's close, then planning.

    The planner gets what the daily run gives it: the prior snapshot, the older ones for a
    lowered exit and the just-reported check, and the month-ago one for the estimate cut.
    """
    dates = [d for d, _ in snaps]
    by_date = dict(snaps)
    cash, pos, orders, last = start_cash, {}, [], {}
    sales, oid, curve, log, state = {}, 0, [], [], {}
    for i, (asof, rows) in enumerate(snaps):
        for r in rows:
            if r.get("price"):
                last[r["ticker"]] = r["price"]
        keep = []
        for o in orders:
            px = last.get(o["t"])
            if o["side"] == "buy" and px is not None and px <= o["price"] * (1 + FILL_TOL):
                cost = o["shares"] * o["price"]
                if cost <= cash + 1e-6:
                    cash -= cost
                    p = pos.setdefault(o["t"], {"shares": 0.0, "avg_price": 0.0})
                    tot = p["shares"] * p["avg_price"] + cost
                    p["shares"] += o["shares"]
                    p["avg_price"] = tot / p["shares"]
                    log.append([asof, "buy", o["t"], o["shares"], o["price"]])
                continue
            if (o["side"] == "sell" and px is not None and o["t"] in pos
                    and px >= o["price"] * (1 - FILL_TOL)):
                sh = min(o["shares"], pos[o["t"]]["shares"])
                cash += sh * o["price"]
                pos[o["t"]]["shares"] -= sh
                log.append([asof, "sell", o["t"], sh, o["price"]])
                if pos[o["t"]]["shares"] <= 1e-9:
                    del pos[o["t"]]
                sales[o["t"]] = asof
                continue
            if o.get("gfd"):
                continue
            keep.append(o)
        orders = keep

        positions = {t: dict(p) for t, p in pos.items()}
        open_orders = {}
        for o in orders:
            open_orders.setdefault(o["t"], []).append(
                {"id": o["id"], "side": o["side"], "shares": o["shares"], "price": o["price"]})
        value = cash + sum(p["shares"] * last.get(t, p["avg_price"]) for t, p in pos.items())
        committed = sum(o["shares"] * o["price"] for o in orders if o["side"] == "buy")
        account = {"total_value": value, "cash": cash, "spendable": max(0.0, cash - committed)}
        recent = {t: d for t, d in sales.items() if _days(d, asof) <= av.REBUY_COOLDOWN_DAYS}
        for t in list(state):
            if t not in positions and not any(o["side"] == "buy"
                                              for o in open_orders.get(t, [])):
                del state[t]
        k = av.REPRICE_LOWER_SNAPSHOTS
        olds = [dates[j] for j in range(i - 2, max(-1, i - k), -1)]
        ma = av.month_ago_date(dates[:i + 1], asof)
        try:
            plan = av.plan(rows, asof, state, positions, open_orders, account, run_date=asof,
                           prior_rows=by_date[dates[i - 1]] if i else None,
                           prior_asof=dates[i - 1] if i else None, recent_sales=recent,
                           older_rows=[by_date[d] for d in olds], older_asofs=olds,
                           month_ago_rows=by_date[ma] if ma else [], month_ago_asof=ma)
        except Exception as e:              # noqa: BLE001 -- report, keep walking
            log.append([asof, "error", "", 0, 0, str(e)[:200]])
            plan = {"items": [], "refusals": ["error"]}
        if not plan.get("refusals"):
            for it in plan.get("items") or []:
                if it["action"] == "cancel":
                    orders = [o for o in orders if o["id"] != it.get("order_id")]
                elif it["action"] in ("place_buy", "place_sell"):
                    if (it["action"] == "place_buy" and it.get("target_total")
                            and it["ticker"] not in state):
                        state[it["ticker"]] = {"target_total": it["target_total"]}
                    oid += 1
                    orders.append({"id": "o%d" % oid, "t": it["ticker"],
                                   "side": "buy" if it["action"] == "place_buy" else "sell",
                                   "shares": float(it["shares"]), "price": it["limit_price"],
                                   "gfd": it.get("time_in_force") == "gfd"})
        value = cash + sum(p["shares"] * last.get(t, p["avg_price"]) for t, p in pos.items())
        curve.append({"d": asof, "value": round(value, 2), "cash": round(cash, 2),
                      "n": len(pos), "pos": {t: p["shares"] for t, p in pos.items()},
                      "px": {t: last.get(t) for t in pos}})
    return {"curve": curve, "log": log, "start_cash": start_cash}


def summarize(r: dict) -> dict:
    c, start = r["curve"], r["start_cash"]
    vals = [x["value"] for x in c]
    peak, dd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        dd = min(dd, v / peak - 1)
    return {
        "days": len(c), "from": c[0]["d"], "to": c[-1]["d"],
        "end_value": round(vals[-1], 2),
        "return_pct": round((vals[-1] / start - 1) * 100, 2),
        "max_drawdown_pct": round(dd * 100, 2),
        "avg_cash_pct": round(statistics.mean(x["cash"] / x["value"] for x in c) * 100, 1),
        "avg_slots_filled": round(statistics.mean(x["n"] for x in c), 1),
        "buys": sum(1 for x in r["log"] if x[1] == "buy"),
        "sells": sum(1 for x in r["log"] if x[1] == "sell"),
        "plan_errors": sum(1 for x in r["log"] if x[1] == "error"),
    }


def contributions(r: dict) -> dict:
    """Dollars each name made: sales minus buys plus what is still held at the end."""
    per = {}
    for x in r["log"]:
        if x[1] in ("buy", "sell"):
            sign = -1 if x[1] == "buy" else 1
            per[x[2]] = per.get(x[2], 0.0) + sign * x[3] * x[4]
    end = r["curve"][-1]
    for t, sh in end["pos"].items():
        per[t] = per.get(t, 0.0) + sh * (end["px"].get(t) or 0)
    return per


# --- requests ----------------------------------------------------------------------------

def validate(req: dict, snaps_dates: list, live: dict = None) -> tuple:
    """(clean request, errors). Only the lab's own options are accepted."""
    errors, clean = [], {}
    if not isinstance(req, dict):
        return None, ["request is not an object"]
    unknown = set(req) - {"settings", "formulas", "from", "to", "label", "question",
                          "source", "asked"}
    if unknown:
        errors.append("unknown fields: %s" % ", ".join(sorted(unknown)))
    settings = {}
    for name, value in (req.get("settings") or {}).items():
        if name not in SETTINGS:
            errors.append("unknown setting %s" % name)
            continue
        _m, _c, lo, hi, integer, label = SETTINGS[name]
        try:
            v = float(value)
        except (TypeError, ValueError):
            errors.append("%s is not a number" % label)
            continue
        if v != v or not lo <= v <= hi:
            errors.append("%s must be %g to %g" % (label, lo, hi))
            continue
        if integer:
            if v != int(v):
                errors.append("%s must be a whole number" % label)
                continue
            v = int(v)
        if live is None or live.get(name) != v:
            settings[name] = v
    formulas = {}
    for kind, choice in (req.get("formulas") or {}).items():
        if kind not in FORMULAS or choice not in FORMULAS[kind]:
            errors.append("unknown formula %s=%s" % (kind, choice))
        elif choice != LIVE_FORMULAS[kind]:
            formulas[kind] = choice
    first, last = (snaps_dates[0], snaps_dates[-1]) if snaps_dates else ("", "")
    if any(kv in NEEDS_EV_EBITDA for kv in formulas.items()):
        first = max(first, EV_EBITDA_FROM)
    frm = str(req.get("from") or first)
    to = str(req.get("to") or last)
    for d in (frm, to):
        try:
            datetime.date.fromisoformat(d)
        except ValueError:
            errors.append("bad date %r" % d)
    if not errors:
        frm, to = max(frm, first), min(to, last)
        n = sum(1 for d in snaps_dates if frm <= d <= to)
        if n < MIN_SNAPSHOTS:
            errors.append("only %d snapshots from %s to %s (need %d)"
                          % (n, frm, to, MIN_SNAPSHOTS))
    if not settings and not formulas and not errors:
        errors.append("nothing differs from the live settings")
    clean.update(settings=settings, formulas=formulas, **{"from": frm, "to": to})
    clean["label"] = str(req.get("label") or "")[:120]
    clean["question"] = str(req.get("question") or "")[:600]
    clean["source"] = "analyst" if req.get("source") == "analyst" else "owner"
    return clean, errors


def describe(req: dict, live: dict) -> str:
    parts = ["%s %s → %s" % (SETTINGS[n][5], _fmt(live.get(n)), _fmt(v))
             for n, v in sorted(req.get("settings", {}).items())]
    parts += ["%s: %s" % (FORMULA_LABELS[k].lower(), FORMULAS[k][v])
              for k, v in sorted(req.get("formulas", {}).items())]
    return "; ".join(parts) or "live settings"


def _fmt(v) -> str:
    return "?" if v is None else ("%g" % v)


def blocked_by(req: dict, decisions: list, today: str) -> str:
    """The rule_decisions entry that keeps an analyst request from running, or ''."""
    keys = list(req.get("settings", {})) + ["%s:%s" % kv for kv in req.get("formulas", {}).items()]
    for key in keys:
        for needle in DECISION_MATCH.get(key, ()):
            for d in decisions or []:
                if needle.lower() not in str(d.get("rule", "")).lower():
                    continue
                if d.get("status") == "declined":
                    return "declined on %s: %s" % (d.get("decided_on"), d.get("rule"))
                if d.get("status") == "tested" and str(d.get("retest") or "") > today:
                    return "tested; retest due %s: %s" % (d.get("retest"), d.get("rule"))
    return ""


def run_request(req: dict, snaps: list, lab_dir: str = None) -> dict:
    """Replay the live settings and the variant over the same dates and compare."""
    live = live_settings()
    window = [s for s in snaps if req["from"] <= s[0] <= req["to"]]
    base = _cached_live(window, lab_dir)
    var = replay(build_planner(req["settings"], req["formulas"], tag="var"), window)
    vs, ls = summarize(var), base["summary"]
    diff = round(vs["return_pct"] - ls["return_pct"], 2)
    verdict = ("within noise" if abs(diff) <= NOISE_PTS
               else "better" if diff > 0 else "worse")
    vc, lc = contributions(var), base["contrib"]
    names = sorted(set(vc) | set(lc), key=lambda t: -abs(vc.get(t, 0) - lc.get(t, 0)))
    return {
        "change": describe(req, live), "live_settings": live,
        "live": ls, "variant": vs, "diff_pts": diff,
        "drawdown_diff_pts": round(vs["max_drawdown_pct"] - ls["max_drawdown_pct"], 2),
        "verdict": verdict, "noise_pts": NOISE_PTS,
        "names": [{"ticker": t, "live": round(lc.get(t, 0), 2),
                   "variant": round(vc.get(t, 0), 2),
                   "diff": round(vc.get(t, 0) - lc.get(t, 0), 2)}
                  for t in names[:8] if abs(vc.get(t, 0) - lc.get(t, 0)) >= 0.01],
        "curve": [[a["d"], a["value"], b["value"]]
                  for a, b in zip(base["curve"], var["curve"])],
        "code_version": code_version(),
    }


def _cached_live(window: list, lab_dir: str) -> dict:
    key = "%s_%s_%d_%s" % (window[0][0], window[-1][0], len(window), code_version())
    path = os.path.join(lab_dir, "cache", "live_%s.json" % key) if lab_dir else None
    if path and os.path.exists(path):
        with open(path) as fh:
            return json.load(fh)
    r = replay(build_planner(tag="base"), window)
    out = {"summary": summarize(r), "contrib": contributions(r),
           "curve": [{"d": x["d"], "value": x["value"]} for x in r["curve"]]}
    if path:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write_json(path, out)
    return out


# --- the queue ---------------------------------------------------------------------------

def _write_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def _append_log(lab_dir: str, line: dict) -> None:
    with open(os.path.join(lab_dir, "log.jsonl"), "a") as fh:
        fh.write(json.dumps(line, sort_keys=True) + "\n")


def read_log(lab_dir: str = LAB_DIR) -> list:
    out = []
    try:
        with open(os.path.join(lab_dir, "log.jsonl")) as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def queued(lab_dir: str = LAB_DIR) -> list:
    out = []
    for p in sorted(glob.glob(os.path.join(lab_dir, "queue", "*.json"))):
        try:
            with open(p) as fh:
                out.append(json.load(fh))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda r: r.get("queued_at", ""))


def enqueue(req: dict, lab_dir: str = LAB_DIR, snaps_dates: list = None,
            decisions: list = None, today: str = None) -> tuple:
    """(id or None, errors). Validates, applies the queue and analyst limits, writes the
    request to queue/. A blocked analyst request is logged so the owner sees it."""
    today = today or datetime.date.today().isoformat()
    if snaps_dates is None:
        snaps_dates = snapshot_dates(lab_dir=lab_dir)
    clean, errors = validate(req, snaps_dates, live_settings())
    if errors:
        return None, errors
    if len(queued(lab_dir)) >= MAX_QUEUED:
        return None, ["the queue is full (%d waiting)" % MAX_QUEUED]
    rid = "%s-%s" % (today, uuid.uuid4().hex[:6])
    # Microseconds, so two requests in the same second still run in the order they came.
    clean.update(id=rid, asked=today, queued_at=datetime.datetime.now().isoformat(
        timespec="microseconds"))
    if clean["source"] == "analyst":
        n = analyst_used(lab_dir, today)
        why = blocked_by(clean, decisions, today)
        if not why and n >= MAX_ANALYST_PER_WEEK:
            why = "the analyst's %d replays this week are used" % MAX_ANALYST_PER_WEEK
        if why:
            _append_log(lab_dir, dict(clean, status="blocked", reason=why))
            return None, [why]
    os.makedirs(os.path.join(lab_dir, "queue"), exist_ok=True)
    _write_json(os.path.join(lab_dir, "queue", rid + ".json"), clean)
    return rid, []


def analyst_used(lab_dir: str, today: str) -> int:
    """The analyst's replays queued or run in today's ISO week (blocked ones don't count)."""
    week = datetime.date.fromisoformat(today).isocalendar()[:2]
    return sum(1 for e in read_log(lab_dir) + queued(lab_dir)
               if e.get("source") == "analyst" and e.get("status") != "blocked"
               and _iso_week(e.get("asked")) == week)


def _iso_week(day):
    try:
        return datetime.date.fromisoformat(str(day)).isocalendar()[:2]
    except ValueError:
        return None


def snapshot_dates(snapshot_dir: str = None, lab_dir: str = LAB_DIR) -> list:
    """Dates only, without loading rows: the history file's keys plus the capture names."""
    snapshot_dir = snapshot_dir or SNAP_DIR
    dates = set()
    hist = os.path.join(lab_dir, HISTORY_FILE)
    idx = hist + ".dates"
    if os.path.exists(idx):
        with open(idx) as fh:
            dates.update(json.load(fh))
    elif os.path.exists(hist):
        with gzip.open(hist, "rt") as fh:
            dates.update(json.load(fh))
    for p in glob.glob(os.path.join(snapshot_dir, "universe_*.json.gz")):
        dates.add(os.path.basename(p)[len("universe_"):-len(".json.gz")])
    return sorted(dates)


def run_queue(lab_dir: str = LAB_DIR, snapshot_dir: str = None) -> int:
    """Run every waiting request, oldest first. One runner at a time (a lock file); a
    second caller returns at once and the first picks up whatever was added meanwhile."""
    snapshot_dir = snapshot_dir or SNAP_DIR
    os.makedirs(os.path.join(lab_dir, "results"), exist_ok=True)
    lock = open(os.path.join(lab_dir, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    done, snaps = 0, None
    try:
        while True:
            waiting = queued(lab_dir)
            if not waiting:
                break
            req = waiting[0]
            qpath = os.path.join(lab_dir, "queue", req["id"] + ".json")
            if snaps is None:
                snaps = load_snapshots(snapshot_dir, lab_dir)
            started = datetime.datetime.now().isoformat(timespec="seconds")
            try:
                res = run_request(req, snaps, lab_dir)
                status, err = "done", ""
            except Exception as e:          # noqa: BLE001 -- log it, keep the queue moving
                res, status, err = {}, "failed", "%s: %s" % (type(e).__name__, e)
            finished = datetime.datetime.now().isoformat(timespec="seconds")
            out = dict(request=req, status=status, error=err, started=started,
                       finished=finished, **res)
            _write_json(os.path.join(lab_dir, "results", req["id"] + ".json"), out)
            line = {k: req.get(k) for k in ("id", "source", "label", "question", "settings",
                                            "formulas", "from", "to", "asked")}
            line.update(status=status, error=err, finished=finished,
                        change=res.get("change"), verdict=res.get("verdict"),
                        diff_pts=res.get("diff_pts"),
                        live_return_pct=(res.get("live") or {}).get("return_pct"),
                        variant_return_pct=(res.get("variant") or {}).get("return_pct"),
                        drawdown_diff_pts=res.get("drawdown_diff_pts"))
            _append_log(lab_dir, line)
            os.remove(qpath)
            done += 1
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    return done


def results_since(lab_dir: str, since: str, source: str = None) -> list:
    """Log lines finished on or after `since` (a date), newest first, for the briefing."""
    out = [e for e in read_log(lab_dir)
           if str(e.get("finished") or e.get("asked") or "")[:10] >= since
           and (source is None or e.get("source") == source)]
    return sorted(out, key=lambda e: str(e.get("finished") or e.get("asked")), reverse=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Backtest lab: replay the planner (read-only).")
    ap.add_argument("--lab-dir", default=LAB_DIR)
    ap.add_argument("--snapshot-dir", default=SNAP_DIR)
    ap.add_argument("--run-queue", action="store_true", help="run every waiting request")
    ap.add_argument("--request", help="one request as JSON; printed, nothing written")
    a = ap.parse_args(argv)
    if a.request:
        snaps = load_snapshots(a.snapshot_dir, a.lab_dir)
        clean, errors = validate(json.loads(a.request), [d for d, _ in snaps], live_settings())
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 2
        res = run_request(clean, snaps, None)
        res.pop("curve")
        print(json.dumps(res, indent=1))
        return 0
    if a.run_queue:
        try:
            n = run_queue(a.lab_dir, a.snapshot_dir)
            print("lab: ran %d replay%s" % (n, "" if n == 1 else "s"))
        except Exception as e:              # noqa: BLE001 -- never fail the daily run
            print("lab: skipped: %s" % e, file=sys.stderr)
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
