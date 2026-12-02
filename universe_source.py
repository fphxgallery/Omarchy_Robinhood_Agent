#!/usr/bin/env python3
"""
Load a point-in-time universe snapshot and normalise it to one canonical row shape.

WHY THIS EXISTS. Every fundamental screener in this repo fetched Finviz LIVE at run time
(`value_screener.get_top_value_stocks` builds an `Overview()` and calls `screener_view()`).
That has three consequences, and all three are why value could never be audited:

  1. Nothing is retained. Yesterday's ranking cannot be reproduced, so no screen premised on
     a CROSS-SECTIONAL RANKING ON FUNDAMENTALS can be backtested. `capture.py` says this at
     length and is correct.
  2. Nothing can be diffed. "This name left the universe" and "this name fell 30%" are
     indistinguishable from a single live pull.
  3. The screen sees only what it already filtered for, so the rejected population — the
     control group a filter has to be measured against — is thrown away at the source.

2026-12-02: the n8n source is gone. Its capture stopped on 2026-09-29, the agent's own
capture (agent_capture.py) replaced it, and the loader below was removed with its key. The
n8n-era snapshots (2026-08-14..09-29) survive only in the replay cache, ~/oil_backtest/
snaps.pkl on the VM, already normalised. What follows is the history of why there were two
sources.

Since 2026-08-14 a snapshot HAS been accumulating, in the n8n `finviz_universe` data table
(44,558 rows, 2026-08-14..2026-08-31, ~3,414 names per weekday). The local
`reports/snapshots/` store that `capture.py` writes went quiet after its first universe file
on the same date. So the live history is the remote one, and this module's job is to make
either readable by the same screening code.

THE TWO SOURCES DISAGREE ON EVERYTHING EXCEPT MEANING, so both are parsed explicitly rather
than sniffed:

    local  (capture.py gz)   dict keyed by ticker, Finviz display names ("Profit M"),
                             percents already divided into FRACTIONS (0.1955), except ROIC
                             which stayed a string ("13.90%").
    n8n    (data table)      flat rows, snake_case ("profit_margin"), percents as STRINGS
                             with a sign and a '%' ("19.53%"), plain numbers as numbers.

Guessing which convention a value follows is not possible in general: an ROE of 1.2 is
"120%" under one reading and "1.2%" under the other, and both occur. So there is no
heuristic here. Each loader states what its source means.

THE SCHEMA-1 TICKER DEFECT. Rows captured under `capture_meta.schema == 1` carry a spurious
leading character on every ticker — Agilent is stored as "AA", not "A". Schema 2 fixed the
capture. Both live in the table, so `_real_ticker` strips the prefix for schema < 2 exactly
as the n8n workflows' `realTicker()` does. Getting this wrong silently renames every company
in the first snapshots to a DIFFERENT REAL COMPANY ("AA" is Alcoa), which is worse than
dropping them.

CLI:
    python3 universe_source.py --local ~/stock_agent_snapshots/universe_2026-12-01.json.gz
"""

import gzip
import json
import os
import sys
from typing import Optional

# --- canonical schema -------------------------------------------------------------------
# Percent-valued fields are stored as PERCENT NUMBERS (19.53 means 19.53%), never fractions.
# Money and share counts are absolute (43_370_000_000.0). Missing stays None; it is never
# defaulted to zero, because a missing ROIC and a zero ROIC rank very differently.
PERCENT_FIELDS = (
    "div_yield_pct", "eps_this_y_pct", "roa_pct", "roe_pct", "roic_pct",
    "profit_margin_pct", "oper_margin_pct", "gross_margin_pct", "inst_own_pct",
    "sma200_pct", "high_52w_pct", "low_52w_pct", "change_pct",
    # Finviz "Volatility W/M": the average daily high-low range over the week/month, in %.
    # Added 2026-10-06; snapshots captured before then read None.
    "volatility_w_pct", "volatility_m_pct",
    # Finviz "Insider Own" and "Insider Trans" (6-month net change in insider shares).
    # Added 2026-10-06, report-only; earlier snapshots read None.
    "insider_own_pct", "insider_trans_pct",
)
NUMERIC_FIELDS = (
    "pe", "forward_pe", "peg", "pb", "ps", "curr_ratio", "debt_eq", "lt_debt_eq",
    "beta", "atr", "rsi", "price", "market_cap", "avg_volume",
    # Finviz EV/EBITDA, added 2026-10-14 and used by no rule yet; earlier snapshots read None.
    "ev_ebitda",
)
TEXT_FIELDS = ("ticker", "company", "sector", "industry", "country", "earnings_date", "asof")

# A held name fetched by ticker because it fell outside the universe filter (2026-10-20).
# Its exit and gates are still checked; the rank never offers it as a buy.
FLAG_FIELDS = ("outside_universe",)

CANONICAL_FIELDS = TEXT_FIELDS + NUMERIC_FIELDS + PERCENT_FIELDS + FLAG_FIELDS


# --- scalar parsing ---------------------------------------------------------------------

def _num(v) -> Optional[float]:
    """A plain number from either a number or a Finviz string. '-' and '' mean absent."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").strip()
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _big(v) -> Optional[float]:
    """Finviz magnitude suffixes: '43.37B' -> 4.337e10. Already-numeric values pass through."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").strip().upper()
    if not s or s == "-":
        return None
    mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}.get(s[-1:])
    if mult:
        head = _num(s[:-1])
        return None if head is None else head * mult
    return _num(s)


def _pct_from_string(v) -> Optional[float]:
    """'19.53%' -> 19.53. The n8n table's convention. A bare number is already a percent."""
    if v is None:
        return None
    s = str(v).replace("%", "").replace(",", "").strip()
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _pct_from_fraction(v) -> Optional[float]:
    """0.1955 -> 19.55. capture.py's convention.

    ROIC is the documented exception: capture.py left it a string ('13.90%'), so a str input
    is read as an already-percent value rather than multiplied by 100 into nonsense.
    """
    if v is None:
        return None
    if isinstance(v, str):
        return _pct_from_string(v)
    n = _num(v)
    return None if n is None else n * 100.0


def _real_ticker(raw_ticker: str, capture_meta) -> str:
    """Strip the schema-1 leading-character defect. See module docstring."""
    t = str(raw_ticker or "").strip().upper()
    schema = 0
    if isinstance(capture_meta, dict):
        schema = _num(capture_meta.get("schema")) or 0
    elif capture_meta:
        try:
            schema = _num(json.loads(capture_meta).get("schema")) or 0
        except (ValueError, TypeError, AttributeError):
            schema = 0
    return t if schema >= 2 else t[1:]


def _blank_row() -> dict:
    return {f: None for f in CANONICAL_FIELDS}


def normalize_local(ticker: str, row: dict, asof: str) -> dict:
    """One `reports/snapshots/universe_*.json.gz` entry -> canonical.

    Percents arrive as FRACTIONS here, not strings. See module docstring.
    """
    out = _blank_row()
    out["ticker"] = str(ticker or "").strip().upper()
    out["asof"] = asof
    for dst, src in (("company", "Company"), ("sector", "Sector"), ("industry", "Industry"),
                     ("country", "Country"), ("earnings_date", "Earnings")):
        out[dst] = row.get(src)
    out["market_cap"] = _big(row.get("Market Cap"))
    out["avg_volume"] = _big(row.get("Avg Volume"))
    for dst, src in (("pe", "P/E"), ("forward_pe", "Forward P/E"), ("peg", "PEG"),
                     ("pb", "P/B"), ("ps", "P/S"), ("curr_ratio", "Curr R"),
                     ("debt_eq", "Debt/Eq"), ("lt_debt_eq", "LTDebt/Eq"),
                     ("beta", "Beta"), ("rsi", "RSI"), ("price", "Price")):
        out[dst] = _num(row.get(src))
    for dst, src in (("div_yield_pct", "Dividend"), ("eps_this_y_pct", "EPS This Y"),
                     ("roa_pct", "ROA"), ("roe_pct", "ROE"), ("roic_pct", "ROIC"),
                     ("profit_margin_pct", "Profit M"), ("oper_margin_pct", "Oper M"),
                     ("gross_margin_pct", "Gross M"), ("inst_own_pct", "Inst Own"),
                     ("sma200_pct", "SMA200"), ("high_52w_pct", "52W High"),
                     ("low_52w_pct", "52W Low"), ("change_pct", "Change %")):
        out[dst] = _pct_from_fraction(row.get(src))
    return out


def normalize_canonical(row: dict, asof: str) -> dict:
    """One agent_capture.py row -> canonical. Already canonical; this fills the blanks.

    Schema 3 writes the canonical shape directly rather than Finviz display names with
    fractional percents, so there is nothing to convert and no convention to guess at. The
    blank row is still the base, so a field the capture did not collect reads as None here
    instead of being absent -- consumers index these rows by key.
    """
    out = _blank_row()
    for k in out:
        if k in row:
            out[k] = row[k]
    out["asof"] = row.get("asof") or asof
    out["ticker"] = str(row.get("ticker") or "").strip().upper()
    return out


def load_local(path: str) -> tuple:
    """Return (asof, rows) from a local universe snapshot, either generation.

    Two formats live under this name and they are told apart by the `schema` key rather
    than by sniffing the rows: schema 3 (agent_capture.py) is canonical already, while the
    older capture.py files carry Finviz display names and fractional percents. Guessing
    between them is exactly the ambiguity this module exists to avoid -- a 1.2 means 120%
    in one and 1.2% in the other.
    """
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt") as fh:
        blob = json.load(fh)
    asof = blob.get("asof")
    raw = blob.get("rows") or {}
    if blob.get("schema", 0) >= 3:
        return asof, [normalize_canonical(r, asof) for r in raw]
    if isinstance(raw, dict):
        return asof, [normalize_local(t, r, asof) for t, r in raw.items()]
    return asof, [normalize_local(r.get("Ticker"), r, asof) for r in raw]


def newest_local(dir_path: str) -> Optional[str]:
    """Path of the newest universe_*.json.gz in a directory, or None."""
    if not os.path.isdir(dir_path):
        return None
    names = sorted(n for n in os.listdir(dir_path)
                   if n.startswith("universe_") and n.endswith(".json.gz"))
    return os.path.join(dir_path, names[-1]) if names else None


def _main(argv) -> int:
    import argparse
    p = argparse.ArgumentParser(description="Load and normalise a universe snapshot.")
    p.add_argument("--local", metavar="PATH", required=True,
                   help="a universe_*.json.gz capture")
    a = p.parse_args(argv)
    asof, rows = load_local(a.local)

    have_roic = sum(1 for r in rows if r["roic_pct"] is not None)
    have_pe = sum(1 for r in rows if r["pe"] is not None)
    print("asof " + str(asof) + "  rows " + str(len(rows)))
    print("  P/E present  " + str(have_pe) + "  ROIC present " + str(have_roic))
    for r in rows[:3]:
        print("  " + str(r["ticker"]).ljust(6) + " pe=" + str(r["pe"]) +
              " roic=" + str(r["roic_pct"]) + "% margin=" + str(r["profit_margin_pct"]) +
              "% cap=" + str(r["market_cap"]))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
