#!/usr/bin/env python3
"""
Screen a universe snapshot and rank the survivors by the Magic Formula.

WHAT THIS REPLACES. `value_screener.get_top_value_stocks()` asks Finviz for names that
already pass its filters, then ranks what comes back. This screens a RETAINED SNAPSHOT of
the whole universe instead (see universe_source.py), which is the same logic run against a
population that still contains everything it rejected. That is the difference between a
screen that can be measured and one that cannot.

THE GATES come from the n8n StockSentiment workflow's `Screen candidates`, which are
stricter and better-reasoned than the ones in value_screener:

  * P/E in [5, 20]. A floor as well as a ceiling: a P/E under 5 is usually a broken
    denominator, not a bargain.
  * Forward P/E <= 1.5x trailing. The one gate neither local screener had, and the sharpest
    of them. A forward P/E far ABOVE the trailing one means consensus expects earnings to
    FALL — the stock is not cheap, it is shrinking. This is exactly the trap that produced
    the `eps_spike` findings on ORC, LPG and FIS: a P/E built on a non-recurring gain looks
    cheap on trailing earnings and is not cheap on any earnings that will recur.
  * Debt/Eq <= 1.0, ROE >= 10%, profit margin >= 5%, market cap >= $300M.
  * No earnings blackout. A +/- 3 day one, carried over from the rotation agent, was
    removed 2026-10-28: it only ever touched NEW positions (top-ups, resting orders and
    every holding went through each print anyway), and a replay of 2026-08-14..10-28
    bought the same 20 names with or without it -- it delayed YALA a week and TIGR five.

THE RANKING is `magic_rank` — earnings yield (1/PE) plus ROIC, competition-ranked and
summed, lowest wins — NOT StockSentiment's four-dimension composite. The composite ranks
`pe`, `roe`, `debt_eq` and `profit_margin` at equal weight, and two of those four are
defective as ranking dimensions:

  * `profit_margin` ranked ACROSS SECTORS ranks industries, not companies. Software margins
    beat grocery margins structurally and permanently; that percentile is largely a sector
    dummy variable wearing a quality costume.
  * `debt_eq` is already a hard gate at 1.0. Ranking it again after gating on it counts the
    same fact twice.

Earnings yield and ROIC are close to orthogonal — one is price, one is operations — and
ROIC is used rather than ROE because it is leverage-neutral (value_screener's docstring has
the NEWT example: 18% ROE on 2.29% ROIC, returns borrowed rather than earned).

A THIRD DIMENSION, SECTOR TREND, was added on 2026-09-04 at the owner's direction and is ON
by default. It ranks each name by the median SMA200 distance of its SECTOR, computed over the
full universe rather than the survivors. Two things must be said plainly about it, because
they are not visible from the output:

  * It is a SECTOR-LEVEL value, so every name in a sector shares its rank. That is the same
    objection raised against `profit_margin` four paragraphs up — a percentile that is largely
    a sector dummy variable. The objection was not withdrawn; the dimension was requested
    anyway, with the trade-off understood.
  * It tilts the ranking TOWARD WHAT HAS ALREADY RISEN, which is the opposite of the thesis
    the gates implement. At equal weight it is a third of the score.

`--no-sector-rotation` restores the two-dimension Magic Formula exactly, and is the honest
comparison to run before trusting the third dimension.

WHAT IS DELIBERATELY ABSENT: an article-count score. StockSentiment blends a Finviz news
count into half the final score as `neglect_score`. Article count is not a signal:

  * It is an inverse market-cap rank in disguise. Large caps are covered daily and small
    caps are not, so the percentile mostly measures size, not mispricing.
  * It measures the VENDOR. The count depends on which outlets Finviz syndicates and whether
    a ticker page parses, which is a scraping artefact, not a fact about the company.
  * Its direction is ambiguous. Zero articles in 30 days reads as "ignored bargain",
    "nothing is happening", and "distressed name that stopped issuing releases" equally.
  * It is non-stationary on the calendar. One earnings release spikes the 30-day count, so
    the same company at the same price ranks differently depending only on where its print
    fell in the window.
  * The weight was indefensible: `(fundamental_score + attention_pct) / 2` gave the article
    count as much weight as P/E, ROE, debt/equity and margin combined.
  * Unreadable pages were assigned `attention_pct = 0.5`, injecting an invented median into
    half the score.

News still belongs in the process as CONTEXT — a headline can disqualify a name (fraud,
going concern, a bid that caps the upside) — but reading headlines is a filter applied to a
ranked list, not a dimension of the rank. That is a judgement made per name, downstream of
this module. Nothing here scores coverage.

CLI:
    python3 universe_screen.py --local reports/snapshots/universe_2026-08-14.json.gz --top 15
    python3 universe_screen.py --top 15                    # newest in ~/stock_agent_snapshots
    python3 universe_screen.py --asof 2026-08-27 --top 15 --json
    python3 universe_screen.py --sectors
    python3 universe_screen.py --history 10 --top 15       # pass streak over the newest 10
"""

import json
import os
import sys
from datetime import date, datetime, timezone
from typing import Optional

# ---------------------------------------------------------------------------------------
# VENDORED. These four pieces were shared modules (ranking.py, countries.py, exclusions.py,
# sectors.py) until 2026-09-01, when the repo was reduced to universe_source.py and this
# file. They are copied in rather than imported so these two modules stand alone.
#
# Their reasoning is copied with them on purpose. Each encodes a defect that was found the
# expensive way, and a maintainer who cannot see WHY a rule exists will eventually decide it
# looks arbitrary and remove it. The git history before this commit holds the original
# modules and their tests if the derivations are ever needed in full.
# ---------------------------------------------------------------------------------------

# --- from ranking.py: competition ranking ----------------------------------------------
# THE BUG THIS FIXES. Every ranker here once used
#     for i, r in enumerate(sorted(rows, ...)): rank = i + 1
# which hands out DISTINCT ranks to IDENTICAL values. Python's sort is stable, so ties were
# broken by input order and the rank-sum treated that ordering artefact as signal. On the
# 2026-08-12 earnings field ten candidates tied on one dimension and were handed ranks 1
# through 11 at random; shuffling the input changed which stocks got bought. Competition
# ranking ("1224") gives tied values the same rank, so a tie contributes equally to every
# tied row and cannot manufacture a difference the data does not contain.


def assign_ranks(rows: list, out_key: str, value_of, reverse: bool = False,
                 missing=None) -> None:
    """Write a competition rank into each row under `out_key`.

    A row whose value is None is treated as `missing`, which must be the WORST possible
    value for that dimension — float("-inf") when higher wins, float("inf") when lower
    wins — so an unverifiable dimension sorts last. We do not reward what we cannot verify.

    Ties share a rank and the next distinct value skips ahead by the number of ties
    (1,2,2,4 — not 1,2,2,3), which keeps the worst possible rank equal to N so the summed
    scale is unchanged.
    """
    def val(r):
        v = value_of(r)
        return missing if v is None else v

    ordered = sorted({val(r) for r in rows}, reverse=reverse)
    rank_of, seen = {}, 0
    counts = {}
    for r in rows:
        counts[val(r)] = counts.get(val(r), 0) + 1
    for v in ordered:
        rank_of[v] = seen + 1
        seen += counts[v]
    for r in rows:
        r[out_key] = rank_of[val(r)]


def rank_sum(rows: list, dims, out_key: str, tiebreak=None) -> list:
    """Apply every dimension, write the summed rank, return sorted best-first.

    `dims` is an iterable of (rank_key, value_of, reverse, missing) tuples. `tiebreak`
    breaks equal sums and must be TOTAL and deterministic — two rows with the same sum and
    the same tiebreak value would otherwise fall back to input order, the very thing this
    exists to eliminate. The ticker is appended underneath as a last resort so a run on the
    same data always produces the same list.
    """
    for rank_key, value_of, reverse, missing in dims:
        assign_ranks(rows, rank_key, value_of, reverse=reverse, missing=missing)
    for r in rows:
        r[out_key] = sum(r[rank_key] for rank_key, _, _, _ in dims)

    def sort_key(r):
        return (r[out_key], tiebreak(r) if tiebreak else 0, str(r.get("ticker", "")))

    return sorted(rows, key=sort_key)


# --- from countries.py + exclusions.py: what this account will not buy -------------------
# A DENYLIST, not an allowlist: everything not named here passes, so legitimate non-US
# holdings are unaffected. Finviz labels mainland Chinese issuers 'China' (BABA, JD, PDD, LI
# all return it), and the cluster is extended to Hong Kong and Macau for the same VIE /
# HFCAA / audit-transparency reasons.
EXCLUDED_COUNTRIES = {"china", "hong kong", "macau"}

# PBR-A cannot be traded on Robinhood at all. PBR is available but excluded by choice —
# Brazilian government-controlled, governance and dividend risk (2026-06-15).
EXCLUDED_TICKERS = {"PBR-A", "PBR"}


def is_excluded_country(country) -> bool:
    """True if the label is excluded, trimmed and case-insensitive."""
    if country is None:
        return False
    return str(country).strip().lower() in EXCLUDED_COUNTRIES


# --- from sectors.py: same economic exposure, different labels ---------------------------
# Industry is the right granularity to start from — Sector is far too coarse — but the raw
# label is not sufficient, and it failed three times on 2026-08-11, each time putting two of
# five slots in a supposedly diversified book onto one trade. Two causes, two mechanisms:
#
#   1. SPLIT LABELS. 'Gold' and 'Other Precious Metals & Mining' are one bet on one metal
#      price. INDUSTRY_EXPOSURE maps several labels onto one group.
#   2. WRONG LABELS. Finviz files Scorpio and Teekay Tankers under 'Oil & Gas Midstream',
#      which elsewhere means pipelines. No industry-level mapping fixes that without also
#      collapsing real midstream names into shipping, so TICKER_EXPOSURE overrides per name.
#
# 'Marine Shipping' has the opposite problem — too coarse, lumping crude tankers, dry bulk
# and container ships into one label despite three freight cycles that routinely diverge.
#
# LIMITATION, stated plainly: these tables are CURATED and therefore incomplete. They encode
# collisions actually observed. A new collision in an uncovered corner still slips through,
# and the fix is to add the pair rather than broaden the groups speculatively — over-grouping
# silently deletes good candidates, which is the more expensive error.
INDUSTRY_EXPOSURE = {
    "Gold": "precious_metals",
    "Silver": "precious_metals",
    "Other Precious Metals & Mining": "precious_metals",
    "Copper": "base_metals",
    "Aluminum": "base_metals",
    "Oil & Gas E&P": "oil_gas_upstream",
    "Oil & Gas Drilling": "oil_gas_upstream",
}

_TANKERS = ["STNG", "TNK", "ASC", "DHT", "FRO", "INSW", "TRMD", "NAT", "TNP", "ECO",
            "HAFN", "TK", "IMPP", "TORO"]
_DRY_BULK = ["SBLK", "GNK", "EGLE", "GOGL", "SB", "HSHP", "NMM", "CTRM", "SHIP", "GRIN"]
_CONTAINER = ["DAC", "GSL", "ZIM", "MATX", "ESEA"]
# Gas carriers ride charter rates for a different cargo than crude or product tankers, so
# they are their own group rather than folded into tanker_shipping.
_GAS_CARRIERS = ["LPG", "GASS", "NVGS", "CCEC", "DLNG", "GLNG", "FLNG"]

TICKER_EXPOSURE = {
    **{t: "tanker_shipping" for t in _TANKERS},
    **{t: "dry_bulk_shipping" for t in _DRY_BULK},
    **{t: "container_shipping" for t in _CONTAINER},
    **{t: "gas_carrier_shipping" for t in _GAS_CARRIERS},
}


def exposure_key(row: dict, industry_key: str = "industry"):
    """The group this row dedupes on, or None when it cannot be determined.

    Precedence: per-ticker override, then industry group, then the raw label. None means
    unknown, and unknown rows must NOT be deduped against each other — a missing label is
    not evidence of overlap.
    """
    ticker = str(row.get("ticker") or "").strip().upper()
    if ticker in TICKER_EXPOSURE:
        return TICKER_EXPOSURE[ticker]
    industry = (row.get(industry_key) or "").strip()
    if not industry:
        return None
    return INDUSTRY_EXPOSURE.get(industry, industry)


def dedupe_by_exposure(rows: list, industry_key: str = "industry") -> list:
    """Keep the highest-ranked candidate per exposure group. Input must be ranked already.

    Rows whose exposure cannot be determined are ALL kept: we do not collapse what we
    cannot verify.
    """
    seen, out = set(), []
    for r in rows:
        group = exposure_key(r, industry_key)
        if group and group in seen:
            continue
        if group:
            seen.add(group)
        out.append(r)
    return out


# ---------------------------------------------------------------------------------------
# end vendored
# ---------------------------------------------------------------------------------------

# ---- gates -------------------------------------------------------------------------------
MIN_PE = 5.0
MAX_PE = 20.0
MAX_FWD_PE_RATIO = 1.6         # a forward P/E far above trailing means consensus expects
                               # earnings to FALL. Was 1.5, moved after measuring: Mercury
                               # General sat between 1.5017 and 1.5048 for ten straight
                               # snapshots, which is not a shrinking business, it is Finviz
                               # rounding two numbers whose true ratio is about 1.5. A
                               # threshold that decides on the third decimal is measuring its
                               # own rounding. Loosening to 1.6 admits 6 names out of 3,407
                               # and drops none, so the band is nearly empty and the gate
                               # keeps doing its real work: STNG 2.87x, PAA 2.10x, KMT 1.79x
                               # still fail. Three of the six admitted are tankers (FRO, DHT,
                               # ASC), which is why exposure dedupe matters more at 1.6.
ALLOW_MISSING_FORWARD_PE = False
MAX_DEBT_EQ = 1.0
MIN_ROE_PCT = 10.0
MIN_PROFIT_MARGIN_PCT = 5.0
MIN_MKT_CAP = 300_000_000.0
MIN_AVG_VOL = 100_000.0

# ---- refusal thresholds ------------------------------------------------------------------
MAX_SNAPSHOT_AGE_DAYS = 5
MIN_UNIVERSE_ROWS = 500
MIN_SURVIVORS = 5

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def days_to_earnings(raw, asof: str) -> Optional[int]:
    """Calendar days from `asof` to a Finviz earnings string ('Aug 26/a'), or None.

    Finviz omits the year, so the nearest of last, this and next year is taken. Without
    that, every January print looks eleven months stale in December. (Until 2026-11-10 a
    date over 180 days away in every year returned None, so CEPU's 'May 12/a' lost its
    stale-date note at 182 days.)
    """
    s = str(raw or "").strip()
    if len(s) < 5:
        return None
    parts = s.split()
    if len(parts) < 2:
        return None
    mo = _MONTHS.get(parts[0][:3].lower())
    if mo is None:
        return None
    try:
        day = int("".join(c for c in parts[1] if c.isdigit())[:2])
        ref = date.fromisoformat(asof)
    except (ValueError, TypeError):
        return None
    best = None
    for year in (ref.year, ref.year - 1, ref.year + 1):
        try:
            diff = (date(year, mo, day) - ref).days
        except ValueError:
            continue
        if best is None or abs(diff) < abs(best):
            best = diff
    return best


def _snapshot_age_days(asof: str) -> int:
    return (datetime.now(timezone.utc).date() - date.fromisoformat(asof)).days


def screen(rows: list, asof: str, *, enforce_freshness: bool = True) -> dict:
    """Apply the gates. Returns {'candidates', 'reject_counts', 'inherited_gates', ...}.

    Refuses loudly rather than returning a thin list. A screen that returns three names
    because the snapshot is broken is indistinguishable, downstream, from a screen that
    returns three names because the market is expensive — so this raises instead.
    """
    if not asof:
        raise ValueError("The snapshot carries no asof date, so there is no way to tell "
                         "which day it describes or whether it is stale. Refusing to screen it.")
    if enforce_freshness:
        age = _snapshot_age_days(asof)
        if age > MAX_SNAPSHOT_AGE_DAYS:
            raise ValueError(
                "Newest snapshot is " + asof + ", " + str(age) + " days old (limit "
                + str(MAX_SNAPSHOT_AGE_DAYS) + "). Screening a stale universe ranks prices "
                "that no longer exist. Check the Finviz Universe Capture workflow.")
    if len(rows) < MIN_UNIVERSE_ROWS:
        raise ValueError(
            "Loaded only " + str(len(rows)) + " universe rows for " + asof + ", expected "
            "thousands. Refusing to screen a partial universe: a short list and a selective "
            "one look identical from here.")

    # The capture filters already enforce cap >= $300M and avg volume > 100K, and both
    # snapshot formats record that in their metadata. The local capture does not carry an
    # avg_volume COLUMN at all (0 of 3,431 rows), so gating on it there would reject the
    # entire universe on a field that is missing, not failing. Where the column exists the
    # gate runs; where it does not, the inheritance is reported rather than assumed silently.
    has_volume = any(r.get("avg_volume") is not None for r in rows)
    inherited = [] if has_volume else ["avg_volume >= 100K (inherited from capture filters; "
                                       "column absent from this snapshot format)"]

    keep, rejects = [], {k: 0 for k in ("incomplete", "pe", "fwd_pe", "no_fwd_pe", "debt",
                                        "roe", "margin", "cap", "vol")}
    for r in rows:
        if not r.get("ticker"):
            continue
        pe, fwd = r.get("pe"), r.get("forward_pe")
        de, roe = r.get("debt_eq"), r.get("roe_pct")
        margin, cap = r.get("profit_margin_pct"), r.get("market_cap")
        if None in (pe, de, roe, margin, cap):
            rejects["incomplete"] += 1
            continue
        if pe < MIN_PE or pe > MAX_PE:
            rejects["pe"] += 1
            continue
        if fwd is None:
            if not ALLOW_MISSING_FORWARD_PE:
                rejects["no_fwd_pe"] += 1
                continue
        elif fwd > pe * MAX_FWD_PE_RATIO:
            rejects["fwd_pe"] += 1
            continue
        if de > MAX_DEBT_EQ:
            rejects["debt"] += 1
            continue
        if roe < MIN_ROE_PCT:
            rejects["roe"] += 1
            continue
        if margin < MIN_PROFIT_MARGIN_PCT:
            rejects["margin"] += 1
            continue
        if cap < MIN_MKT_CAP:
            rejects["cap"] += 1
            continue
        if has_volume:
            vol = r.get("avg_volume")
            if vol is None or vol < MIN_AVG_VOL:
                rejects["vol"] += 1
                continue
        row = dict(r)
        row["days_to_earnings"] = days_to_earnings(r.get("earnings_date"), asof)
        row["fwd_pe_ratio"] = None if fwd is None else round(fwd / pe, 3)
        keep.append(row)

    if len(keep) < MIN_SURVIVORS:
        raise ValueError(
            "Screen returned only " + str(len(keep)) + " names from " + str(len(rows))
            + " universe rows for " + asof + ", floor is " + str(MIN_SURVIVORS)
            + ". Rejections: " + json.dumps(rejects) + ". Either the thresholds are wrong or "
            "the snapshot is malformed; refusing to hand on a shortlist that barely matched.")

    return {"asof": asof, "universe_rows": len(rows), "candidates": keep,
            "reject_counts": rejects, "inherited_gates": inherited,
            "sector_strength": sector_strength(rows)}


# --- sector rotation ---------------------------------------------------------------------
# WHAT THIS MEASURES, and it is narrower than the name suggests. There is no index feed, no
# sector ETF series and no fund-flow data anywhere in this system, so "rotation" here is not
# money moving between sectors — it is not observed. It is the median name in a sector
# trading above or below its own 200-day moving average, plus the share of the sector doing
# so. That is a TREND-PARTICIPATION measure, and calling it rotation is a convenience.
#
# WHY sma200_pct AND NOT A PRICE SERIES. The n8n table starts 2026-08-14, so the longest
# window it can support is about three weeks — far too short to separate a rotation from a
# fortnight of noise. `sma200_pct` arrives per name already carrying a ~200-session lookback,
# so a SINGLE snapshot yields a longer-horizon reading than the whole retained history could.
# It is present for 3,411 of 3,411 rows, so nothing is imputed.
#
# MEDIAN, NOT MEAN, and breadth reported beside it. A mean is dragged by one name up 400%;
# the median says where the typical member sits. Breadth then distinguishes "most of the
# sector is participating" from "the median is positive because two megacaps carry it".
#
# COMPUTED ON THE FULL UNIVERSE, NEVER ON THE SURVIVORS. This is the part that would be
# easiest to get subtly wrong. The gated candidates are, by construction, the cheap names;
# measuring sector strength on them would ask "how are cheap stocks in this sector doing"
# and then feed that back into ranking cheap stocks. `screen()` therefore computes this from
# `rows` — everything the snapshot held, rejects included — before any gate is applied.
#
# THE HONEST CAVEAT, because this dimension has a defect the others do not. It is a
# SECTOR-LEVEL value, so every name in a sector receives the SAME rank. That is structurally
# the same objection this file raises against ranking `profit_margin` across sectors: a
# percentile that is largely a sector dummy variable. It is here because it was asked for as
# a rank dimension, and it does what a rank dimension does — at equal weight with earnings
# yield and ROIC it is a third of the score, and it will systematically favour whatever has
# already risen, which is the opposite of the value thesis the rest of this file implements.
# `--no-sector-rotation` returns the two-dimension Magic Formula exactly.
MIN_SECTOR_NAMES = 15            # below this a sector median is a small-sample artefact


def sector_strength(rows: list) -> dict:
    """{sector: {"median_sma200_pct", "breadth_pct", "n"}} from the FULL universe.

    Sectors thinner than MIN_SECTOR_NAMES are omitted rather than reported weakly — a
    median over nine names is not a sector reading, and a caller that sees a key expects
    one. An omitted sector ranks as unknown downstream, not as weak.
    """
    buckets = {}
    for r in rows:
        s, v = r.get("sector"), r.get("sma200_pct")
        if s and v is not None:
            buckets.setdefault(s, []).append(v)
    out = {}
    for s, vs in buckets.items():
        if len(vs) < MIN_SECTOR_NAMES:
            continue
        vs.sort()
        mid = len(vs) // 2
        median = vs[mid] if len(vs) % 2 else (vs[mid - 1] + vs[mid]) / 2.0
        out[s] = {
            "sector": s,
            "n": len(vs),
            "median_sma200_pct": round(median, 4),
            "breadth_pct": round(100.0 * sum(1 for v in vs if v > 0) / len(vs), 2),
        }
    return out


def rank(candidates: list, strength: Optional[dict] = None) -> list:
    """Magic Formula rank-sum: earnings yield + ROIC, lowest combined rank wins.

    Earnings yield is 1/PE, which is monotonic in PE over the gated range (PE >= 5 > 0), so
    it cannot flip sign on a negative denominator here. Competition ranks via ranking.py, so
    ties share a rank instead of being separated by input order. A missing ROIC sorts last on
    quality rather than being imputed: we do not reward what we cannot verify.

    `strength` is the sector_strength() map. When it is None the ranking is the two-dimension
    Magic Formula and is bit-for-bit what it was before rotation existed — that is the point
    of the default, so the rotation dimension can be switched off and compared against.
    """
    rows = [dict(c) for c in candidates]
    for r in rows:
        pe = r.get("pe")
        r["earnings_yield"] = (1.0 / pe * 100.0) if pe else None
        r["roic"] = r.get("roic_pct")
        st = (strength or {}).get(r.get("sector"))
        r["sector_median_sma200_pct"] = None if st is None else st["median_sma200_pct"]
        r["sector_breadth_pct"] = None if st is None else st["breadth_pct"]

    dims = [("ey_rank", lambda r: r.get("earnings_yield"), True, float("-inf")),
            ("roic_rank", lambda r: r.get("roic"), True, float("-inf"))]
    if strength:
        # Missing sorts last here as everywhere else: a sector too thin to measure is not
        # awarded a middling score, which would be an invented number.
        dims.append(("sector_rank", lambda r: r.get("sector_median_sma200_pct"),
                     True, float("-inf")))

    ranked = rank_sum(
        rows,
        dims=dims,
        out_key="magic_rank",
        tiebreak=lambda r: -(r.get("earnings_yield") or float("-inf")),
    )
    for i, r in enumerate(ranked):
        r["rank_position"] = i + 1
    return ranked


# =========================================================================================
# MULTI-SNAPSHOT: durability, drift, and having nothing to do
# =========================================================================================
# Everything above ranks ONE morning. A single snapshot can only ask "is this cheap and
# profitable today", and a screen that can only ask that has to produce a fresh answer every
# day whether or not anything changed — which is how stock_picks ended up holding five
# consecutive rows for SLDE, each labelled a repeat pick, because the design had no way to
# say "the same business still clears the bar, there is no decision here".
#
# A SERIES asks the question that actually matters: has it KEPT clearing the bar, and is the
# business getting better or worse while it does. That is measurable now — the table holds a
# daily snapshot per weekday since 2026-08-14 — and nothing in this system reads it.
#
# The metrics are chosen to match what actually moves at this cadence. Finviz restates
# fundamentals when a company reports, so most days a ratio is unchanged and the variation is
# a step, not a wobble. Between 2026-08-14 and 2026-08-31 Agilent's ROIC went 13.90 -> 13.08,
# ROE 21.33 -> 20.97 and D/E 0.47 -> 0.54, so the drift is real and directional rather than
# noise around a constant. Price, by contrast, moves every day, so cheapness moves every day
# while quality moves in steps. Those are different signals and are reported separately.

MIN_STREAK_DEFAULT = 3


def build_history(series: list) -> dict:
    """{ticker: {asof: row}} from [(asof, rows), ...]. Later snapshots win on duplicates."""
    hist = {}
    for asof, rows in series:
        for r in rows:
            t = r.get("ticker")
            if t:
                hist.setdefault(t, {})[asof] = r
    return hist


def _gate_verdict(row: dict, asof: str) -> bool:
    """Does this single row clear the gates? The one-snapshot rules, applied per day.

    Deliberately reuses the thresholds above rather than restating them: a durability metric
    built on a second, drifting copy of the gates would measure the copy.
    """
    pe, fwd = row.get("pe"), row.get("forward_pe")
    de, roe = row.get("debt_eq"), row.get("roe_pct")
    margin, cap = row.get("profit_margin_pct"), row.get("market_cap")
    if None in (pe, de, roe, margin, cap):
        return False
    if pe < MIN_PE or pe > MAX_PE:
        return False
    if fwd is None:
        if not ALLOW_MISSING_FORWARD_PE:
            return False
    elif fwd > pe * MAX_FWD_PE_RATIO:
        return False
    if de > MAX_DEBT_EQ or roe < MIN_ROE_PCT or margin < MIN_PROFIT_MARGIN_PCT:
        return False
    if cap < MIN_MKT_CAP:
        return False
    return not (row.get("avg_volume") is not None and row["avg_volume"] < MIN_AVG_VOL)


def durability(series: list) -> dict:
    """Per-ticker record across the series. Returns {ticker: metrics}.

    ABSENT IS NOT FAILED, and conflating the two is the trap this function exists to avoid.
    A name missing from a snapshot may have been delisted, may have fallen under the capture's
    own cap or volume floor, or the capture may simply have been short that day. None of those
    is the same as "the business stopped clearing the bar", and counting them as failures would
    punish a company for a scraping gap. `present` and `passed` are therefore counted
    separately, and the streak below breaks only on a real, observed failure.

    Metrics per ticker:
      present        snapshots the ticker appeared in
      passed         snapshots where it cleared the gates
      pass_rate      passed / present, or None when never present
      streak         consecutive PASSES ending at the newest snapshot it appeared in;
                     absences are skipped, an observed failure ends it
      first / last   oldest and newest asof it appeared in
      drift          {metric: {"first","last","delta","direction"}} for the gate metrics
      newly_passing  it fails at the start of the window and passes at the end
      newly_failing  the reverse — the exit signal a rank slip is not
    """
    hist = build_history(series)
    order = [asof for asof, _ in series]
    out = {}
    for ticker, by_date in hist.items():
        dates = [d for d in order if d in by_date]
        if not dates:
            continue
        verdicts = [(d, _gate_verdict(by_date[d], d)) for d in dates]
        passed = sum(1 for _, ok in verdicts if ok)

        streak = 0
        for _, ok in reversed(verdicts):
            if not ok:
                break
            streak += 1

        first_row, last_row = by_date[dates[0]], by_date[dates[-1]]
        drift = {}
        for m in ("pe", "forward_pe", "roic_pct", "roe_pct", "profit_margin_pct",
                  "debt_eq", "price"):
            a, b = first_row.get(m), last_row.get(m)
            if a is None or b is None:
                continue
            delta = round(b - a, 4)
            drift[m] = {"first": a, "last": b, "delta": delta,
                        "direction": "flat" if delta == 0 else ("up" if delta > 0 else "down")}

        out[ticker] = {
            "ticker": ticker,
            "present": len(dates),
            "snapshots": len(order),
            "passed": passed,
            "pass_rate": round(passed / len(dates), 3),
            "streak": streak,
            "first": dates[0],
            "last": dates[-1],
            "drift": drift,
            "newly_passing": (not verdicts[0][1]) and verdicts[-1][1],
            "newly_failing": verdicts[0][1] and (not verdicts[-1][1]),
        }
    return out


def rank_durable(series: list, n: int = 15, min_streak: int = MIN_STREAK_DEFAULT,
                 tradable_only: bool = True, one_per_industry: bool = False,
                 enforce_freshness: bool = True, sector_rotation: bool = True) -> dict:
    """Screen the NEWEST snapshot, then require a pass streak before ranking.

    The streak is a GATE, not a rank dimension. Blending "days passed" into magic_rank would
    let a long streak buy forgiveness for an expensive multiple, and would mean a name's score
    changed daily for no reason other than the passage of time. Either a business has cleared
    the bar consistently or it has not; among those that have, the ranking is unchanged.

    A short history cannot support the gate. With fewer snapshots than `min_streak` the
    requirement is reported as unmet rather than quietly relaxed — otherwise the first run
    after a capture outage would silently become a one-day screen wearing a durability label.

    `enforce_freshness` applies to the NEWEST snapshot only, since that is the one whose
    prices a decision would be made on. It exists because replaying a historical window is a
    legitimate use of this function and the freshness guard would otherwise refuse every such
    call — the guard is there to stop a STALE LIVE run, not to stop a deliberate replay.
    """
    if not series:
        raise ValueError("No snapshots supplied; there is nothing to screen.")
    newest_asof, newest_rows = series[-1]
    dur = durability(series)

    res = screen(newest_rows, newest_asof, enforce_freshness=enforce_freshness)
    ranked = rank(res["candidates"], res["sector_strength"] if sector_rotation else None)
    if tradable_only:
        ranked = apply_tradability(ranked)

    for r in ranked:
        d = dur.get(r["ticker"], {})
        r["streak"] = d.get("streak", 0)
        r["pass_rate"] = d.get("pass_rate")
        r["present"] = d.get("present", 0)
        r["drift"] = d.get("drift", {})
        r["newly_passing"] = d.get("newly_passing", False)

    enough = len(series) >= min_streak
    durable = [r for r in ranked if r["streak"] >= min_streak] if enough else []
    if one_per_industry:
        durable = dedupe_by_exposure(durable)
        ranked = dedupe_by_exposure(ranked)

    return {
        "asof": newest_asof,
        "window": [series[0][0], newest_asof],
        "snapshots": len(series),
        "min_streak": min_streak,
        "streak_gate_met": enough,
        "universe_rows": res["universe_rows"],
        "reject_counts": res["reject_counts"],
        "inherited_gates": res["inherited_gates"],
        "sector_strength": res["sector_strength"],
        "ranked": ranked,
        "durable": durable,
        "top": (durable if enough else ranked)[:n],
        "newly_failing": sorted(t for t, d in dur.items() if d["newly_failing"]),
        "durability": dur,
    }


def changes(previous: list, current: list) -> dict:
    """What actually changed between two ranked lists of tickers.

    The output that makes 'nothing to do' expressible. A screen that can only print a top-N
    reports a decision every single day; this reports whether there WAS one.
    """
    prev, cur = [str(t).upper() for t in previous], [str(t).upper() for t in current]
    ps, cs = set(prev), set(cur)
    moved = {}
    for t in ps & cs:
        a, b = prev.index(t) + 1, cur.index(t) + 1
        if a != b:
            moved[t] = {"from": a, "to": b}
    return {"added": sorted(cs - ps), "removed": sorted(ps - cs),
            "held": sorted(ps & cs), "moved": moved,
            "unchanged": prev == cur}


# =========================================================================================
# BUY-BELOW PRICES, THE WATCHLIST, AND THESIS BREAKS
# =========================================================================================
# A ranked list says which businesses are worth owning. It does not say at what price, and
# without a price it has to be re-read every day to find out whether today is the day. That
# is the loop that produced five consecutive SLDE picks.
#
# WHAT A BUY-BELOW PRICE HERE IS, AND WHAT IT IS NOT. It is NOT intrinsic value. Intrinsic
# value is owner earnings discounted at a rate, and this system has neither owner earnings
# (Finviz reports accounting EPS, not cash the owner can take out) nor any basis for choosing
# a discount rate. Claiming a DCF from a screener row would be a made-up number wearing a
# respectable name.
#
# It is a PRICE AT WHICH THE MULTIPLE IS ACCEPTABLE: the price at which this company's
# earnings would be bought at TARGET_PE, then discounted again by MARGIN_OF_SAFETY_PCT. That
# is a much weaker claim than intrinsic value and it is the one the data actually supports.
# Stated plainly so nobody later mistakes it for a valuation model.
#
# The EPS used is the LOWER of trailing and forward. Both are in the snapshot, they disagree
# whenever consensus expects earnings to move, and taking the worse of two figures you were
# given is the cheapest conservatism available. It also makes the buy-below price agree with
# the MAX_FWD_PE_RATIO gate instead of arguing with it.

TARGET_PE = 12.5                 # the multiple worth paying for a business that clears the
                                 # quality gates; the reciprocal of an 8% earnings yield
MARGIN_OF_SAFETY_PCT = 25.0      # discount applied under that, for being wrong


def buy_below_price(row: dict) -> Optional[dict]:
    """The price below which this name is worth buying, or None if it cannot be computed.

    Returns the working, not just the answer, so a number is never quotable without the
    assumptions that produced it.
    """
    price, pe, fwd = row.get("price"), row.get("pe"), row.get("forward_pe")
    if not price or not pe or pe <= 0:
        return None
    eps_trailing = price / pe
    eps_forward = (price / fwd) if (fwd and fwd > 0) else None
    eps_used = min(eps_trailing, eps_forward) if eps_forward is not None else eps_trailing
    basis = "forward" if (eps_forward is not None and eps_forward < eps_trailing) else "trailing"

    fair = eps_used * TARGET_PE
    buy_below = fair * (1.0 - MARGIN_OF_SAFETY_PCT / 100.0)
    return {
        "price": round(price, 4),
        "eps_trailing": round(eps_trailing, 4),
        "eps_forward": None if eps_forward is None else round(eps_forward, 4),
        "eps_used": round(eps_used, 4),
        "eps_basis": basis,
        "target_pe": TARGET_PE,
        "margin_of_safety_pct": MARGIN_OF_SAFETY_PCT,
        "fair_price": round(fair, 4),
        "buy_below": round(buy_below, 4),
        # How far the price must FALL to reach the buy-below level. Negative means it is
        # already there.
        "discount_needed_pct": round((price - buy_below) / price * 100.0, 2),
        "actionable": price <= buy_below,
    }


# --- thesis breaks -----------------------------------------------------------------------
# THE CENTRAL DISTINCTION IN THIS WHOLE FILE.
#
# The n8n Paper Portfolio exits "on the first date that name stops passing the screen". That
# conflates two unrelated events, and one of them is not a reason to sell anything:
#
#   THE BUSINESS DETERIORATED — ROE collapsed, leverage blew out, margins halved, or
#   consensus now expects earnings to fall. The reason you owned it is gone. That is a sell.
#
#   THE PRICE WENT UP — the multiple left the screen's range, or two other companies got
#   cheaper and this one slipped from third to sixth. Nothing happened to the business. On a
#   name you already own, a rising P/E driven by a rising price is the thesis WORKING.
#
# So a thesis break is checked against the QUALITY gates only. MIN_PE, MAX_PE and the ranking
# are all deliberately absent from this list: they decide what to BUY, never what to keep.
THESIS_GATES = ("roe", "debt", "margin", "forward_earnings")


def thesis_break(row: dict) -> list:
    """Reasons the reason for owning this is gone. Empty list means the thesis is intact."""
    out = []
    roe, de = row.get("roe_pct"), row.get("debt_eq")
    margin = row.get("profit_margin_pct")
    pe, fwd = row.get("pe"), row.get("forward_pe")

    if roe is not None and roe < MIN_ROE_PCT:
        out.append("ROE %.2f%% below the %.0f%% floor" % (roe, MIN_ROE_PCT))
    if de is not None and de > MAX_DEBT_EQ:
        out.append("debt/equity %.2f above the %.2f ceiling" % (de, MAX_DEBT_EQ))
    if margin is not None and margin < MIN_PROFIT_MARGIN_PCT:
        out.append("profit margin %.2f%% below the %.0f%% floor" % (margin, MIN_PROFIT_MARGIN_PCT))
    if pe and pe > 0 and fwd and fwd > pe * MAX_FWD_PE_RATIO:
        out.append("forward P/E %.2f is %.2fx trailing %.2f — consensus expects earnings to fall"
                   % (fwd, fwd / pe, pe))
    # 2026-11-07: VISN reported a loss and Finviz blanked its P/E. A blank or negative
    # trailing P/E on a row that has a price means trailing earnings are gone; a data
    # glitch is caught by the two-snapshot confirmation, not by ignoring the gate.
    if row.get("price") and (pe is None or pe <= 0):
        out.append("no positive trailing P/E — trailing earnings are negative or missing")
    return out


# --- the persisted watchlist --------------------------------------------------------------
# The one piece of state in the system. It is a JSON data file rather than a third module,
# so the repo stays two Python files.
#
# WHAT IT IS FOR. A ranked list is recomputed from scratch every run and therefore remembers
# nothing: not when a business first qualified, not what price you decided was worth paying,
# not that you already looked at it yesterday and concluded the same thing. Without that
# memory the only possible output is a fresh top-N every day, which is the behaviour this
# whole change exists to remove.
#
# WHAT IT IS NOT. Not a portfolio and not a broker record. `status` is a note about your own
# intent; nothing here places, tracks or reconciles an order, and nothing reads a real
# position. A file saying "owned" is a reminder, not a holding.
#
# THE BUY-BELOW PRICE IS STICKY ON PURPOSE, and this is the design decision most likely to
# look like a bug later. It is set when a name is ADDED and then left alone while the thesis
# holds. Recomputing it every run would let a falling price drag the buy-below price down
# with it — earnings estimates get cut, EPS falls, "fair value" falls, and the level you were
# waiting for chases the stock all the way down. That is not patience, it is capitulation
# with extra steps. The current level is always reported alongside the stored one so the
# divergence is visible, and re-anchoring is an explicit act (`--reanchor`), never a silent one.

WATCHLIST_VERSION = 1
DEFAULT_WATCHLIST = "watchlist.json"


def load_watchlist(path: str = DEFAULT_WATCHLIST) -> dict:
    """Read the watchlist, or return an empty one. A malformed file raises rather than
    being silently replaced — overwriting the only state in the system because it failed to
    parse would destroy exactly the memory this file exists to keep."""
    if not os.path.exists(path):
        return {"version": WATCHLIST_VERSION, "updated": None, "entries": {}}
    with open(path) as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or "entries" not in data:
        raise ValueError(path + " is not a watchlist (no 'entries' key). Refusing to "
                         "overwrite it; move it aside if you meant to start fresh.")
    return data


def save_watchlist(wl: dict, path: str = DEFAULT_WATCHLIST) -> None:
    """Write atomically. A half-written watchlist is worse than a stale one."""
    wl["version"] = WATCHLIST_VERSION
    wl["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(wl, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def update_watchlist(series: list, path: str = DEFAULT_WATCHLIST,
                     min_streak: int = MIN_STREAK_DEFAULT, add_top: int = 10,
                     reanchor: bool = False, tradable_only: bool = True,
                     enforce_freshness: bool = True, dry_run: bool = False,
                     sector_rotation: bool = True) -> dict:
    """Reconcile the watchlist against the newest snapshot. Returns the actions taken.

    Four things happen, in this order, and the order matters: a thesis break is decided
    BEFORE anything is added, so a name cannot be dropped and re-added in the same run.

      1. THESIS CHECK on every entry, against the quality gates only.
      2. PRICE CHECK on every surviving entry — has it reached its buy-below level.
      3. ADD durable, well-ranked names that are not already tracked.
      4. STALE CHECK — an entry absent from the newest snapshot is flagged, never dropped.
         Absence is not a verdict; see durability().
    """
    if not series:
        raise ValueError("No snapshots supplied; nothing to reconcile against.")
    newest_asof, newest_rows = series[-1]
    by_ticker = {r["ticker"]: r for r in newest_rows if r.get("ticker")}

    wl = load_watchlist(path)
    entries = wl.setdefault("entries", {})
    acts = {"asof": newest_asof, "added": [], "thesis_broken": [], "actionable": [],
            "missing": [], "reanchored": [], "held": []}

    # 1 + 2 + 4 — existing entries
    for ticker, e in list(entries.items()):
        row = by_ticker.get(ticker)
        if row is None:
            e["missing_since"] = e.get("missing_since") or newest_asof
            acts["missing"].append(ticker)
            continue
        e.pop("missing_since", None)
        breaks = thesis_break(row)
        if breaks:
            e["status"] = "thesis_broken"
            e["thesis_broken_on"] = newest_asof
            e["thesis_break_reasons"] = breaks
            acts["thesis_broken"].append({"ticker": ticker, "reasons": breaks})
            continue
        val = buy_below_price(row)
        e["last_seen"] = newest_asof
        e["last_price"] = None if val is None else val["price"]
        e["current_buy_below"] = None if val is None else val["buy_below"]
        if reanchor and val is not None:
            e["buy_below"] = val["buy_below"]
            e["valuation"] = val
            e["anchored_on"] = newest_asof
            acts["reanchored"].append(ticker)
        anchor_level = e.get("buy_below")
        if val is not None and anchor_level is not None and val["price"] <= anchor_level:
            acts["actionable"].append({"ticker": ticker, "price": val["price"],
                                       "buy_below": anchor_level})
        else:
            acts["held"].append(ticker)

    # 3 — additions
    res = rank_durable(series, n=add_top, min_streak=min_streak,
                       tradable_only=tradable_only, enforce_freshness=enforce_freshness,
                       sector_rotation=sector_rotation)
    for r in res["top"]:
        t = r["ticker"]
        if t in entries:
            continue
        val = buy_below_price(r)
        if val is None:
            continue
        entries[t] = {
            "ticker": t, "company": r.get("company"), "sector": r.get("sector"),
            "industry": r.get("industry"), "added_on": newest_asof,
            "anchored_on": newest_asof, "streak_at_add": r.get("streak"),
            "magic_rank_at_add": r.get("magic_rank"), "status": "watching",
            "buy_below": val["buy_below"], "valuation": val,
            "last_seen": newest_asof, "last_price": val["price"],
            "current_buy_below": val["buy_below"],
        }
        acts["added"].append({"ticker": t, "buy_below": val["buy_below"],
                              "price": val["price"],
                              "discount_needed_pct": val["discount_needed_pct"],
                              "actionable": val["actionable"]})
        # A name can qualify and ALREADY be below its level — a cheap business does not wait
        # politely to be discovered. Found by running this: on the 2026-08-14 capture five of
        # the first eight additions were already through their price, and the first version of
        # this loop filed all eight as "waiting" because only pre-existing entries were ever
        # price-checked. The add path and the hold path must ask the same question.
        if val["actionable"]:
            acts["actionable"].append({"ticker": t, "price": val["price"],
                                       "buy_below": val["buy_below"], "new": True})

    if not dry_run:
        save_watchlist(wl, path)
    # THE RECONCILED WATCHLIST TRAVELS WITH THE ACTIONS, and this is the fix for a bug that
    # made --dry-run lie. The caller used to render the report against a watchlist RE-READ
    # FROM DISK. On a real run that is harmless, because the save above happened first and
    # disk and memory agree. On a dry run nothing is written, so the report described the
    # PREVIOUS run's prices while the actions above described today's -- and a preview whose
    # whole purpose is to say what the real run will do was the one form that got it wrong.
    #
    # Observed 2026-09-04: ECO, MCY and UVE rose above their anchors between 09-01 and 09-03.
    # In memory they were correctly held. The stale disk copy still showed them BELOW, so the
    # WAITING filter (last_price > buy_below) excluded them, and being held they appeared in
    # no other section either. Three names vanished from a 22-name report with nothing
    # indicating anything was missing. The dry run showed 19; the real run showed 22.
    acts["watchlist"] = wl
    acts["entries"] = len(entries)
    acts["streak_gate_met"] = res["streak_gate_met"]
    acts["dry_run"] = dry_run
    return acts


def watchlist_report(acts: dict, wl: dict) -> str:
    """The daily output, whose most common form should be 'nothing to do'."""
    L = ["watchlist " + str(acts["entries"]) + " names   snapshot " + str(acts["asof"])]
    if not acts.get("streak_gate_met"):
        L.append("NOTE: not enough history for the streak gate; additions came from a "
                 "one-day ranking.")
    if acts["dry_run"]:
        L.append("DRY RUN — nothing was written.")

    if acts["thesis_broken"]:
        L.append("")
        L.append("SELL — the reason for owning these is gone:")
        for b in acts["thesis_broken"]:
            L.append("  " + b["ticker"] + ": " + "; ".join(b["reasons"]))

    if acts["actionable"]:
        L.append("")
        L.append("BUY — reached the price decided in advance:")
        for a in acts["actionable"]:
            L.append("  %-6s $%.2f  at or below the $%.2f level%s"
                     % (a["ticker"], a["price"], a["buy_below"],
                        "   (added this run)" if a.get("new") else ""))

    if acts["added"]:
        L.append("")
        L.append("NEW TO THE WATCHLIST:")
        for a in acts["added"]:
            # Two different denominators, on purpose. "How far must it fall" is a fraction
            # of today's PRICE, because that is the move being waited for. "How far below the
            # level is it" is a fraction of the LEVEL, because that is what it is below.
            # Using one denominator for both reads as a single number and is wrong in one of
            # the two directions every time.
            price, level = a["price"], a["buy_below"]
            if price <= level:
                where = "ALREADY %.1f%% below it" % ((level - price) / level * 100.0)
            else:
                where = "needs to fall %.1f%%" % ((price - level) / price * 100.0)
            L.append("  %-6s $%.2f  buy below $%.2f  — %s" % (a["ticker"], a["price"],
                                                              a["buy_below"], where))

    if acts["missing"]:
        L.append("")
        L.append("NOT IN THE NEWEST SNAPSHOT (flagged, not dropped): "
                 + ", ".join(acts["missing"]))

    if not (acts["thesis_broken"] or acts["actionable"] or acts["added"]):
        L.append("")
        L.append("NOTHING TO DO. " + str(len(acts["held"])) + " names held their thesis and "
                 "none reached its price.")

    actionable_now = {a["ticker"] for a in acts["actionable"]}
    waiting = [(t, e) for t, e in wl.get("entries", {}).items()
               if e.get("status") == "watching" and e.get("last_price")
               and e.get("buy_below") and t not in actionable_now
               and e["last_price"] > e["buy_below"]]
    if waiting:
        L.append("")
        L.append("WAITING — still above the stored level:")
        for t, e in sorted(waiting, key=lambda kv: (kv[1]["last_price"] / kv[1]["buy_below"])):
            gap = (e["last_price"] - e["buy_below"]) / e["last_price"] * 100.0  # % of price
            drift = ""
            cur = e.get("current_buy_below")
            if cur is not None and abs(cur - e["buy_below"]) > 0.005:
                drift = "   (level today would be $%.2f, anchored %s)" % (cur, e["anchored_on"])
            L.append("  %-6s $%.2f  ->  $%.2f   must fall %.1f%%%s"
                     % (t, e["last_price"], e["buy_below"], gap, drift))

    # EVERY ENTRY MUST APPEAR SOMEWHERE. The sections above are each conditional, and an
    # entry can satisfy none of them -- no price in the newest snapshot, or no anchor stored
    # -- in which case it used to be omitted with nothing said. A watchlist report that
    # quietly describes a subset of the watchlist is the same failure as the stale-disk bug
    # above, arrived at by a different route, so the remainder is named rather than dropped.
    shown = ({a["ticker"] for a in acts["actionable"]}
             | {b["ticker"] for b in acts["thesis_broken"]}
             | {a["ticker"] for a in acts["added"]}
             | set(acts["missing"]) | {t for t, _ in waiting})
    unaccounted = sorted(set(wl.get("entries", {})) - shown)
    if unaccounted:
        L.append("")
        L.append("NO PRICE OR NO LEVEL — nothing can be said about these yet: "
                 + ", ".join(unaccounted))
    return "\n".join(L)


def apply_tradability(rows: list) -> list:
    """Drop names this account cannot or will not buy: excluded countries, excluded tickers.

    Kept OUT of `screen()` on purpose. Those gates are facts about the BROKER and the
    operator, not about the business, so a research or backtest caller should be able to see
    the unfiltered ranking and a trading caller should not.
    """
    return [r for r in rows
            if not is_excluded_country(r.get("country"))
            and str(r.get("ticker", "")).upper() not in EXCLUDED_TICKERS]


def top_value(rows: list, asof: str, n: int = 15, *, tradable_only: bool = True,
              one_per_industry: bool = False, enforce_freshness: bool = True,
              sector_rotation: bool = True) -> dict:
    """Screen, rank, and return the top n. `one_per_industry` is OFF by default.

    `dedupe_by_exposure` keeps one name per economic exposure group. That is right when the
    output is a portfolio (it is what stops a book becoming three tanker companies) and wrong
    when the output is research, because the names it removes are the within-sector
    runners-up any per-sector question is asking about. So the caller chooses.

    `sector_rotation` adds sector trend participation as a third rank dimension; see the
    sector_strength() header for what it does and does not measure.
    """
    res = screen(rows, asof, enforce_freshness=enforce_freshness)
    ranked = rank(res["candidates"], res["sector_strength"] if sector_rotation else None)
    if tradable_only:
        ranked = apply_tradability(ranked)
    if one_per_industry:
        ranked = dedupe_by_exposure(ranked)
    res["ranked"] = ranked
    res["top"] = ranked[:n]
    return res


def _fmt_sectors(strength: dict) -> str:
    """The sector strength table, strongest first."""
    if not strength:
        return ("No sector had at least %d names with an SMA200 reading, so sector strength "
                "was not computed." % MIN_SECTOR_NAMES)
    L = ["sector                     n   median vs 200d SMA   breadth above",
         "-" * 66]
    for st in sorted(strength.values(), key=lambda s: -s["median_sma200_pct"]):
        L.append("%-24s %4d   %+8.2f%%            %5.1f%%"
                 % (st["sector"], st["n"], st["median_sma200_pct"], st["breadth_pct"]))
    return "\n".join(L)


def _fmt(rows: list) -> str:
    out = []
    for r in rows:
        out.append(
            str(r["rank_position"]).rjust(3) + "  " + str(r["ticker"]).ljust(6)
            + str(r.get("company", ""))[:28].ljust(30)
            + "P/E " + format(r["pe"], ".2f").rjust(6)
            + "  fwd " + (format(r["forward_pe"], ".2f").rjust(6) if r.get("forward_pe") else "   n/a")
            + " (" + (format(r["fwd_pe_ratio"], ".2f") if r.get("fwd_pe_ratio") else "n/a") + "x)"
            + "  EY " + format(r["earnings_yield"], ".1f").rjust(5) + "%"
            + "  ROIC " + (format(r["roic"], ".1f").rjust(6) if r.get("roic") is not None else "   n/a") + "%"
            + "  D/E " + format(r["debt_eq"], ".2f").rjust(5)
            + (("  sect " + format(r["sector_median_sma200_pct"], "+.1f").rjust(6) + "%")
               if r.get("sector_median_sma200_pct") is not None else "")
            + "  magic " + str(r["magic_rank"]).rjust(4)
            + "  [" + str(r.get("sector", ""))[:20] + "]")
    return "\n".join(out)


def _fmt_history(res: dict) -> str:
    """The multi-snapshot report, including the case where there is nothing to do."""
    L = []
    w = res["window"]
    L.append("window " + w[0] + " -> " + w[1] + "   " + str(res["snapshots"])
             + " snapshots   universe " + str(res["universe_rows"]))
    L.append("passed today's gates: " + str(len(res["ranked"]))
             + "   held the gates " + str(res["min_streak"]) + "+ snapshots running: "
             + str(len(res["durable"])))
    for note in res["inherited_gates"]:
        L.append("inherited: " + note)

    if not res["streak_gate_met"]:
        L.append("")
        L.append("NOT ENOUGH HISTORY. " + str(res["snapshots"]) + " snapshots loaded but the "
                 "streak gate needs " + str(res["min_streak"]) + ". Showing the single-day "
                 "ranking instead, UNFILTERED by durability — treat it as a one-day screen, "
                 "which is what it is.")

    if res["newly_failing"]:
        L.append("")
        L.append("STOPPED CLEARING THE GATES during this window: "
                 + ", ".join(res["newly_failing"]))
        L.append("  That is a thesis break, not a rank slip. It is the only sell signal here.")

    L.append("")
    for r in res["top"]:
        flag = "  NEW" if r.get("newly_passing") else ""
        roic = r.get("roic")
        L.append(str(r["rank_position"]).rjust(3) + "  " + str(r["ticker"]).ljust(6)
                 + str(r.get("company", ""))[:26].ljust(28)
                 + "P/E " + format(r["pe"], ".2f").rjust(6)
                 + "  EY " + format(r["earnings_yield"], ".1f").rjust(5) + "%"
                 + "  ROIC " + (format(roic, ".1f").rjust(6) if roic is not None else "   n/a") + "%"
                 + (("  sect " + format(r["sector_median_sma200_pct"], "+.1f").rjust(6) + "%")
                    if r.get("sector_median_sma200_pct") is not None else "")
                 + "  magic " + str(r["magic_rank"]).rjust(4)
                 + "  streak " + str(r.get("streak", 0)).rjust(2) + "/" + str(r.get("present", 0))
                 + flag)
        d = r.get("drift") or {}
        moves = []
        for m, label in (("roic_pct", "ROIC"), ("roe_pct", "ROE"), ("debt_eq", "D/E"),
                         ("profit_margin_pct", "margin")):
            if m in d and d[m]["delta"]:
                moves.append(label + " " + format(d[m]["first"], ".2f") + "->"
                             + format(d[m]["last"], ".2f"))
        if moves:
            L.append("       drift: " + " | ".join(moves))
    return "\n".join(L)


def _main(argv) -> int:
    import argparse
    import universe_source as src

    p = argparse.ArgumentParser(description="Screen and rank a retained universe snapshot.")
    p.add_argument("--local", metavar="PATH", help="one snapshot file")
    p.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"),
                   help="the daily captures; used when --local is not given (default "
                        "%(default)s)")
    p.add_argument("--asof", help="with --snapshot-dir, the capture for this date")
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--history", type=int, metavar="N",
                   help="load the newest N snapshots and require a pass streak")
    p.add_argument("--min-streak", type=int, default=MIN_STREAK_DEFAULT,
                   help="consecutive passing snapshots required (default %d)" % MIN_STREAK_DEFAULT)
    p.add_argument("--all-countries", action="store_true",
                   help="skip the broker/country tradability filter")
    p.add_argument("--one-per-industry", action="store_true")
    p.add_argument("--no-sector-rotation", action="store_true",
                   help="rank on earnings yield and ROIC only, dropping the sector trend "
                        "dimension (the two-dimension Magic Formula)")
    p.add_argument("--sectors", action="store_true",
                   help="print the sector strength table and exit")
    p.add_argument("--stale-ok", action="store_true",
                   help="screen a snapshot older than the freshness limit (backtests only)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--watchlist", metavar="PATH", default=DEFAULT_WATCHLIST,
                   help="watchlist file (default %(default)s)")
    p.add_argument("--update-watchlist", action="store_true",
                   help="reconcile the watchlist against the newest snapshot and report")
    p.add_argument("--reanchor", action="store_true",
                   help="reset every stored buy-below price to today's level (deliberate)")
    p.add_argument("--dry-run", action="store_true",
                   help="with --update-watchlist, report without writing")
    a = p.parse_args(argv)

    def series(n: int) -> list:
        """The newest n captures, oldest first (up to --asof when given)."""
        if a.local:
            return [src.load_local(a.local)]
        import glob
        paths = sorted(q for q in glob.glob(os.path.join(a.snapshot_dir, "universe_*.json.gz"))
                       if not a.asof or os.path.basename(q)[9:19] <= a.asof)
        if not paths:
            p.error("no universe_*.json.gz in %s%s" % (a.snapshot_dir,
                                                       " on or before " + a.asof if a.asof
                                                       else ""))
        return [src.load_local(q) for q in paths[-n:]]

    if a.sectors:
        _, rows = series(1)[-1]
        st = sector_strength(rows)
        if a.json:
            print(json.dumps(st, indent=1, sort_keys=True))
            return 0
        print(_fmt_sectors(st))
        return 0

    if a.update_watchlist:
        acts = update_watchlist(series(a.history or 10), path=a.watchlist, min_streak=a.min_streak,
                                add_top=a.top, reanchor=a.reanchor,
                                tradable_only=not a.all_countries,
                                enforce_freshness=not a.stale_ok, dry_run=a.dry_run,
                                sector_rotation=not a.no_sector_rotation)
        if a.json:
            # The watchlist rides along for the report's benefit; it is not part of the
            # actions record and the file itself is the place to read it from.
            print(json.dumps({k: v for k, v in acts.items() if k != "watchlist"},
                             indent=1, default=str))
            return 0
        print(watchlist_report(acts, acts["watchlist"]))
        return 0

    if a.history:
        if a.local:
            p.error("--history reads --snapshot-dir; --local is a single capture")
        res = rank_durable(series(a.history), n=a.top, min_streak=a.min_streak,
                           tradable_only=not a.all_countries,
                           one_per_industry=a.one_per_industry,
                           enforce_freshness=not a.stale_ok,
                           sector_rotation=not a.no_sector_rotation)
        if a.json:
            print(json.dumps(res["top"], indent=1, default=str))
            return 0
        print(_fmt_history(res))
        return 0

    asof, rows = series(1)[-1]
    res = top_value(rows, asof, n=a.top, tradable_only=not a.all_countries,
                    one_per_industry=a.one_per_industry,
                    enforce_freshness=not a.stale_ok,
                    sector_rotation=not a.no_sector_rotation)
    if a.json:
        print(json.dumps(res["top"], indent=1, default=str))
        return 0
    print("snapshot " + str(res["asof"]) + "   universe " + str(res["universe_rows"])
          + "   passed gates " + str(len(res["candidates"]))
          + "   ranked " + str(len(res["ranked"])))
    print("rejects: " + json.dumps(res["reject_counts"]))
    for note in res["inherited_gates"]:
        print("inherited: " + note)
    print()
    print(_fmt(res["top"]))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
