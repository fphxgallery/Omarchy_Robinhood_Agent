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
    python3 universe_source.py --local reports/snapshots/universe_2026-08-14.json.gz
    python3 universe_source.py --n8n --asof 2026-08-31
    python3 universe_source.py --n8n --list-dates
"""

import gzip
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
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


# --- n8n data table ---------------------------------------------------------------------

N8N_BASE_URL = os.environ.get("N8N_BASE_URL", "")
N8N_UNIVERSE_TABLE_ID = os.environ.get("N8N_UNIVERSE_TABLE_ID", "jQ79TgogoLEFyT0s")

# The public API caps `limit` at 250 and rejects anything larger outright, so this is a
# hard ceiling and not a tuning knob. Paging is cursor-based: a response carries
# `nextCursor` when more rows follow, and there is no skip/offset parameter at all.
_PAGE = 250
_ROWS_PATH = "/api/v1/data-tables/" + N8N_UNIVERSE_TABLE_ID + "/rows"


def _n8n_key() -> str:
    key = os.environ.get("N8N_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "N8N_API_KEY is not set, so the finviz_universe table cannot be read. The n8n "
            "public API at " + N8N_BASE_URL + " answers 401 without it. Create a key in n8n "
            "under Settings -> n8n API and export it; this module never stores one."
        )
    return key


def _encode(params: dict) -> str:
    """Query string the data-table API accepts.

    `filter` is validated twice: the value must be a JSON string AND must arrive with every
    reserved character percent-encoded. urlencode's quote_plus leaves enough of them intact
    that the server rejects the request, so each value is quoted explicitly with safe="".
    """
    return "&".join(k + "=" + urllib.parse.quote(str(v), safe="") for k, v in params.items())


# Cloudflare fronts the n8n instance and answers 403 (error 1010,
# "browser_signature_banned") to urllib's default `Python-urllib/3.x` User-Agent, BEFORE the
# request ever reaches n8n. The failure is easy to misread as an auth problem and is not one:
# with no key at all the same URL answers 401, so a 403 here means the request was refused at
# the edge and the key was never checked. Any non-urllib UA is accepted -- curl's works
# unchanged -- so this states honestly what it is rather than impersonating a browser.
_USER_AGENT = "stock-agent/1.0 (+universe_source.py)"


def _n8n_get(path: str, params: dict) -> dict:
    url = N8N_BASE_URL.rstrip("/") + path + "?" + _encode(params)
    req = urllib.request.Request(url, headers={"X-N8N-API-KEY": _n8n_key(),
                                               "Accept": "application/json",
                                               "User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError("n8n API " + str(e.code) + " on " + path + ": " + body) from None


def _n8n_pages(params: dict):
    """Yield each page of rows, following `nextCursor` until the table runs out.

    MEASURED, AND THE REASON EVERY PARAMETER IS RESENT ON EVERY PAGE: a cursor alone does
    NOT carry the query. Sending only `cursor` silently drops `filter` and `sortBy` and
    resumes over the unfiltered table — asking for one asof returned page one correctly,
    then poured the other 44,000 rows in behind it, with no error to notice. The bug is
    invisible unless you count. Resending `filter`/`sortBy`/`limit` alongside the cursor
    keeps the query intact, so that is what this does.
    """
    page = _n8n_get(_ROWS_PATH, params)
    while True:
        rows = page.get("data") or []
        if rows:
            yield rows
        cursor = page.get("nextCursor")
        if not cursor or not rows:
            return
        page = _n8n_get(_ROWS_PATH, dict(params, cursor=cursor))


def normalize_n8n(row: dict) -> dict:
    """One finviz_universe row -> canonical. Percents arrive as '19.53%' strings."""
    out = _blank_row()
    out["ticker"] = _real_ticker(row.get("ticker"), row.get("capture_meta"))
    out["asof"] = row.get("asof")
    for k in ("company", "sector", "industry", "country", "earnings_date"):
        out[k] = row.get(k)
    out["market_cap"] = _big(row.get("market_cap"))
    out["avg_volume"] = _big(row.get("avg_volume"))
    for dst, src in (("pe", "pe"), ("forward_pe", "forward_pe"), ("peg", "peg"),
                     ("pb", "pb"), ("ps", "ps"), ("curr_ratio", "curr_ratio"),
                     ("debt_eq", "debt_eq"), ("lt_debt_eq", "lt_debt_eq"),
                     ("beta", "beta"), ("rsi", "rsi"), ("price", "price")):
        out[dst] = _num(row.get(src))
    for dst, src in (("div_yield_pct", "div_yield"), ("eps_this_y_pct", "eps_this_y"),
                     ("roa_pct", "roa"), ("roe_pct", "roe"), ("roic_pct", "roi"),
                     ("profit_margin_pct", "profit_margin"), ("oper_margin_pct", "oper_margin"),
                     ("gross_margin_pct", "gross_margin"), ("inst_own_pct", "inst_own"),
                     ("sma200_pct", "sma200"), ("high_52w_pct", "high_52w"),
                     ("low_52w_pct", "low_52w"), ("change_pct", "change")):
        out[dst] = _pct_from_string(row.get(src))
    return out


def newest_snapshot_date() -> Optional[str]:
    """The most recent asof, in ONE request.

    Sorting is reliable on the first page, and a snapshot is ~3,400 rows against a 250-row
    page, so the whole page is the newest date. This exists because the common case — "screen
    today" — should not pay for the full-table scan that enumerating every date requires.
    """
    page = _n8n_get(_ROWS_PATH, {"limit": 1, "sortBy": "asof:desc"})
    rows = page.get("data") or []
    return rows[0].get("asof") if rows else None


def list_snapshot_dates(limit: int = 40) -> list:
    """Distinct asof values present in the table, newest first.

    The data-table API has no DISTINCT and drops sorting once paging starts, so the only
    honest way to enumerate dates is to walk the table and collect them. That is the whole
    table — ~44,000 rows in pages of 250, about 25 seconds. Reach for
    `newest_snapshot_date()` instead whenever one date is all you need.
    """
    dates = set()
    for rows in _n8n_pages({"limit": _PAGE}):
        for r in rows:
            d = r.get("asof")
            if d:
                dates.add(d)
    return sorted(dates, reverse=True)[:limit]


def load_n8n(asof: Optional[str] = None) -> tuple:
    """Return (asof, rows) for one snapshot from the n8n finviz_universe table.

    `asof=None` means the newest snapshot present. Rows come back canonical.
    """
    if asof is None:
        asof = newest_snapshot_date()
        if not asof:
            raise RuntimeError("finviz_universe returned no rows at all, so there is no "
                               "snapshot to screen. Check the Finviz Universe Capture workflow.")

    filt = json.dumps({"type": "and", "filters": [
        {"columnName": "asof", "condition": "eq", "value": asof}]}, separators=(",", ":"))
    rows = []
    for got in _n8n_pages({"limit": _PAGE, "filter": filt, "sortBy": "ticker:asc"}):
        rows.extend(got)
    return asof, [normalize_n8n(r) for r in rows]


def load_n8n_range(limit: int = 10, asofs: Optional[list] = None) -> list:
    """Return [(asof, rows), ...] for several snapshots, OLDEST FIRST.

    `asofs` names the snapshots explicitly; otherwise the newest `limit` are used. Ordering
    is oldest-first because every consumer of this walks forward through time, and a list
    that reads newest-first invites an off-by-one in the direction of the drift it reports.

    THIS IS THE POINT OF RETAINING SNAPSHOTS. A single snapshot answers "is this cheap and
    profitable this morning". Only a series answers "has it been, and is it getting better or
    worse", which is the question the whole capture exists to make askable. Nothing else in
    this system reads more than one day at a time.

    Cost is real and worth stating: each snapshot is ~3,400 rows, so ten snapshots is ~34,000
    rows over the data-table API in pages of 250. That is a slow call, not a cheap one.
    """
    if asofs is None:
        asofs = list_snapshot_dates(limit=limit)
        if not asofs:
            raise RuntimeError("finviz_universe returned no rows at all, so there is no "
                               "history to read. Check the Finviz Universe Capture workflow.")
    out = []
    for d in sorted(set(asofs)):
        out.append(load_n8n(d))
    return out


def load_local_range(paths: list) -> list:
    """Return [(asof, rows), ...] for several capture.py snapshots, OLDEST FIRST."""
    loaded = [load_local(p) for p in paths]
    return sorted(loaded, key=lambda t: str(t[0]))


# --- local capture.py snapshot -----------------------------------------------------------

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
    p.add_argument("--local", metavar="PATH", help="a capture.py universe_*.json.gz")
    p.add_argument("--n8n", action="store_true", help="read the finviz_universe data table")
    p.add_argument("--asof", help="snapshot date for --n8n (default: newest)")
    p.add_argument("--list-dates", action="store_true", help="list snapshot dates and exit")
    p.add_argument("--history", type=int, metavar="N",
                   help="with --n8n, load the newest N snapshots instead of one")
    a = p.parse_args(argv)

    if a.list_dates:
        for d in list_snapshot_dates():
            print(d)
        return 0
    if a.n8n and a.history:
        series = load_n8n_range(limit=a.history)
        print("loaded " + str(len(series)) + " snapshots: "
              + ", ".join(d + " (" + str(len(r)) + ")" for d, r in series))
        return 0
    if a.local:
        asof, rows = load_local(a.local)
    elif a.n8n:
        asof, rows = load_n8n(a.asof)
    else:
        p.error("pass --local PATH or --n8n")
        return 2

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
