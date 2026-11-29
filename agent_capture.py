#!/usr/bin/env python3
"""Capture one day's Finviz universe to a local snapshot file.

WHY THIS EXISTS. The snapshot history has been produced by an n8n workflow since
2026-08-14, and it stopped on 2026-09-29 without saying so. Everything downstream kept
working on stale data until agent_value.py's staleness check refused to trade -- which is
the right failure, but it is a refusal, not a capture. This brings the capture into the
agent, where the daily run either produces today's snapshot or stops before the planner
reads anything.

THIS IS A PORT, NOT A REWRITE. The n8n workflow's logic is three years of small corrections
and every one of them is load-bearing. Carried over verbatim:

  THE TICKER COMES FROM data-boxover-ticker, NEVER THE CELL TEXT. The ticker cell holds a
  logo fallback letter before the link, so stripping tags concatenates that letter onto the
  symbol -- Agilent becomes "AA", which is Alcoa, a different real company. The first
  snapshots carry that defect and universe_source still repairs them by schema number.

  THE HEADER IS CHECKED BEFORE ANY ROW IS KEPT. Finviz column order is positional; if the
  layout moves, rows parse fine and mean something else. A moved column must stop the
  capture, not quietly rewrite history.

  A PARTIAL CAPTURE IS WORSE THAN NONE. A missing day is visible in the date list; a short
  day looks complete and is not, and neither can be re-fetched afterwards because the
  numbers have moved on. So: every planned page must arrive, at least 500 names must parse,
  and at least 90% of the reported universe must be present, or nothing is written.

WHAT IS DELIBERATELY DIFFERENT. Rows are written canonical (snake_case, percents as percent
numbers) under schema 3 rather than in capture.py's old display-name-and-fractions shape.
That old shape is the one universe_source's docstring warns about: a value of 1.2 means
120% under one reading and 1.2% under the other, and both occur. Writing canonical means
the ambiguity never enters the file.
"""

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://finviz.com/screener"
FILTERS = "cap_smallover,sh_avgvol_o100"

# WHY THE CAPTURE IS PARTITIONED BY SECTOR. Finviz refuses any offset past 1,000 rows with a
# 403 -- r=981 returns a page, r=1001 does not -- while the base universe is ~3,384 names.
# A single query therefore cannot reach two thirds of it, which is almost certainly what
# stopped the n8n capture on 2026-09-29: it plans pages from the reported total, hits the
# 403, and refuses to write a partial day, every day, silently.
#
# Each sector is well inside the cap (the largest, Financial, is ~671) and the eleven sum to
# exactly the unpartitioned total, so sector is both a complete partition and a self-checking
# one: the per-sector totals are compared against the whole-universe probe below, and a
# sector that ever approaches 1,000 refuses rather than silently truncating.
SECTORS = ("basicmaterials", "communicationservices", "consumercyclical",
           "consumerdefensive", "energy", "financial", "healthcare", "industrials",
           "realestate", "technology", "utilities")
OFFSET_CAP = 1000               # measured: the first offset Finviz answers with 403
VIEW = "151"
COLUMNS = ("1,2,3,4,5,6,7,8,9,10,11,14,17,18,20,21,26,27,28,32,33,34,35,37,38,39,40,41,48,49,50,51,54,"
           "57,58,59,63,65,66,67,68,145")
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
PAGE_SIZE = 20
PAGE_DELAY_S = 1.2          # the n8n capture's batchInterval; polite and proven
SCHEMA = 3

MIN_UNIVERSE = 500          # below this it is a throttle or a broken filter, not a market
MIN_COVERAGE = 0.90         # fraction of the reported universe that must actually parse

# Positional. The header check below exists because this ordering is the only thing binding
# a column's meaning to its position.
EXPECTED = ["Ticker", "Company", "Sector", "Industry", "Country", "Market Cap", "P/E",
            "Forward P/E", "PEG", "P/S", "P/B", "Dividend", "EPS This Y", "EPS Next Y",
            "EPS Next 5Y", "Sales Past 5Y", "Insider Own", "Insider Trans", "Inst Own",
            "ROA", "ROE", "ROIC", "Curr R",
            "LTDebt/Eq", "Debt/Eq", "Gross M", "Oper M", "Profit M", "Beta", "ATR",
            "Volatility W", "Volatility M", "SMA200",
            "52W High", "52W Low", "RSI", "Avg Volume", "Price", "Change %", "Volume",
            "Earnings", "EV/EBITDA"]

# Canonical destination for each column, matching universe_source's schema. Percent columns
# are parsed from "19.53%" to 19.53; money and volume from "1.03B" to 1030000000.0.
KEYS = ["ticker", "company", "sector", "industry", "country", "market_cap", "pe",
        "forward_pe", "peg", "ps", "pb", "div_yield_pct", "eps_this_y_pct", "eps_next_y_pct",
        "eps_next_5y_pct", "sales_past_5y_pct", "insider_own_pct", "insider_trans_pct",
        "inst_own_pct", "roa_pct", "roe_pct",
        "roic_pct", "curr_ratio", "lt_debt_eq", "debt_eq", "gross_margin_pct",
        "oper_margin_pct", "profit_margin_pct", "beta", "atr", "volatility_w_pct",
        "volatility_m_pct", "sma200_pct", "high_52w_pct",
        "low_52w_pct", "rsi", "avg_volume", "price", "change_pct", "volume", "earnings_date",
        # Finviz column 145 (found 2026-10-14 by probing the header). Report-only for now:
        # captured to build history for a replay of an enterprise-value earnings yield
        # against 1/PE in the rank. Earlier snapshots read None.
        "ev_ebitda"]

NUMERIC = {"pe", "forward_pe", "peg", "ps", "pb", "curr_ratio", "lt_debt_eq", "debt_eq",
           "beta", "atr", "rsi", "price", "ev_ebitda"}
PERCENT = {"div_yield_pct", "eps_this_y_pct", "eps_next_y_pct", "eps_next_5y_pct",
           "sales_past_5y_pct", "inst_own_pct", "roa_pct", "roe_pct", "roic_pct",
           "gross_margin_pct", "oper_margin_pct", "profit_margin_pct", "sma200_pct",
           "high_52w_pct", "low_52w_pct", "change_pct", "volatility_w_pct",
           "insider_own_pct", "insider_trans_pct",
           "volatility_m_pct"}
BIG = {"market_cap", "avg_volume", "volume"}
TEXT = {"ticker", "company", "sector", "industry", "country", "earnings_date"}

_SUFFIX = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


class CaptureError(Exception):
    """The capture cannot be trusted. Nothing is written."""


# --- parsing ------------------------------------------------------------------------------

def strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    for ent, ch in (("&amp;", "&"), ("&nbsp;", " "), ("&#39;", "'"), ("&quot;", '"'),
                    ("&lt;", "<"), ("&gt;", ">")):
        s = s.replace(ent, ch)
    return s.strip()


def _num(v):
    if v in (None, "", "-"):
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _pct(v):
    if v in (None, "", "-"):
        return None
    return _num(str(v).replace("%", ""))


def _big(v):
    if v in (None, "", "-"):
        return None
    t = str(v).replace(",", "").strip()
    mult = _SUFFIX.get(t[-1:].upper())
    if mult:
        n = _num(t[:-1])
        return None if n is None else n * mult
    return _num(t)


# WHY THE PAGE IS READ AS JSON. On 2026-10-19 Finviz replaced the screener's HTML table with
# a page drawn in the browser; the rows now arrive in an embedded JSON block
# (<script type="application/json" data-ssr-props=...>) with every requested column as a
# full-precision number. That block is read first; the old table parser stays as a fallback.
_SSR = re.compile(r'<script type="application/json" data-ssr-props="[^"]*">([\s\S]*?)</script>')

# JSON field -> canonical key. Percents arrive as percent numbers (19.53), market cap in
# millions, volumes absolute, the earnings date as an ISO timestamp.
JSON_NUMBERS = {
    "PE": "pe", "forwardPE": "forward_pe", "PEG": "peg", "PS": "ps", "PB": "pb",
    "evEbitda": "ev_ebitda", "epsYoY": "eps_this_y_pct", "epsYoY1": "eps_next_y_pct",
    "estLTGrowth": "eps_next_5y_pct", "sales5Years": "sales_past_5y_pct",
    "insiderOwn": "insider_own_pct", "insiderTrans": "insider_trans_pct",
    "instOwn": "inst_own_pct", "roa": "roa_pct", "roe": "roe_pct", "roi": "roic_pct",
    "curRatio": "curr_ratio", "ltdebtEq": "lt_debt_eq", "debtEq": "debt_eq",
    "grossMargin": "gross_margin_pct", "operMargin": "oper_margin_pct",
    "netMargin": "profit_margin_pct", "dividendYield": "div_yield_pct", "beta": "beta",
    "averageTrueRange": "atr", "volatility1w": "volatility_w_pct",
    "volatility4w": "volatility_m_pct", "sma200": "sma200_pct", "high52w": "high_52w_pct",
    "low52w": "low_52w_pct", "rsi": "rsi", "averageVolume": "avg_volume", "price": "price",
    "change": "change_pct", "volume": "volume",
}
# The fields the rules read: a page whose rows lack any of these refuses, like a moved column.
JSON_REQUIRED = ("PE", "forwardPE", "roe", "roi", "debtEq", "netMargin", "sma200", "price",
                 "marketCap", "averageVolume")
_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov",
               "Dec")


def _ssr(html: str):
    for block in _SSR.findall(html or ""):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance((d.get("data") or {}).get("rows"), list):
            return d
    return None


def _earnings_text(iso):
    """'2026-11-05T08:30:00' -> 'Nov 05/b', the old Finviz form the screen parses; /b before
    the open, /a after."""
    try:
        d = datetime.datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return "%s %02d/%s" % (_MONTH_ABBR[d.month - 1], d.day, "b" if d.hour < 12 else "a")


def parse_json_rows(d: dict, asof: str, *, check: bool = False) -> list:
    out = []
    if check:
        # A field one company lacks is omitted (no P/E for a loss); a field no row carries
        # means the data changed.
        seen = set()
        for r in d["data"]["rows"]:
            seen.update((r.get("numbers") or {}).keys())
        missing = [k for k in JSON_REQUIRED if k not in seen]
        if missing:
            raise CaptureError("Finviz row data changed. Missing: %s. Refusing to write rows "
                               "that are not comparable to earlier snapshots." % missing)
    for r in d["data"]["rows"]:
        text, nums = r.get("text") or {}, r.get("numbers") or {}
        if not text.get("ticker"):
            continue
        rec = {"asof": asof, "ticker": text["ticker"].strip().upper()}
        for k in ("company", "sector", "industry", "country"):
            rec[k] = text.get(k) or None
        rec["earnings_date"] = _earnings_text(text.get("earningsDate"))
        mc = nums.get("marketCap")
        rec["market_cap"] = float(mc) * 1e6 if isinstance(mc, (int, float)) else None
        for src_key, key in JSON_NUMBERS.items():
            v = nums.get(src_key)
            rec[key] = float(v) if isinstance(v, (int, float)) else None
        out.append(rec)
    return out


def parse_total(html: str) -> int:
    d = _ssr(html)
    if d is not None:
        m = None
        total = int(d["data"].get("totalCount") or 0)
    else:
        m = re.search(r"#\d+\s*/\s*([\d,]+)\s*Total", html, re.I)
    if d is None and not m:
        raise CaptureError("could not read the universe size from Finviz: the page layout "
                           "changed, or the request was blocked. Refusing to plan a partial "
                           "capture.")
    if d is None:
        total = int(m.group(1).replace(",", ""))
    if total < MIN_UNIVERSE:
        raise CaptureError("universe is %d names, floor is %d. That is a throttle or a "
                           "broken filter, not a small market." % (total, MIN_UNIVERSE))
    return total


def parse_total_in_sector(html: str, sector: str) -> int:
    """Like parse_total, but a small sector is legitimate so there is no floor."""
    d = _ssr(html)
    if d is not None:
        return int(d["data"].get("totalCount") or 0)
    m = re.search(r"#\d+\s*/\s*([\d,]+)\s*Total", html, re.I)
    if not m:
        raise CaptureError("could not read the universe size for sector %s: the layout "
                           "changed, or the request was blocked." % sector)
    return int(m.group(1).replace(",", ""))


def plan_pages(total: int) -> list:
    return list(range(1, total + 1, PAGE_SIZE))


def check_header(table_html: str) -> None:
    first_row = re.search(r"<tr[\s\S]*?</tr>", table_html, re.I)
    if not first_row:
        raise CaptureError("a screener_table had no rows.")
    ths = [strip_tags(t) for t in re.findall(r"<th[\s\S]*?</th>", first_row.group(0), re.I)]
    missing = [h for h in EXPECTED if h not in ths]
    if missing:
        raise CaptureError("Finviz column layout changed. Missing: %s. Refusing to write "
                           "rows that are not comparable to earlier snapshots." % missing)


def parse_page(html: str, asof: str, *, check: bool = False) -> list:
    d = _ssr(html)
    if d is not None:
        return parse_json_rows(d, asof, check=check)
    tm = re.search(r'<table[^>]*class="[^"]*screener_table[^"]*"[^>]*>([\s\S]*?)</table>',
                   html, re.I)
    if not tm:
        raise CaptureError("a page had no screener_table. The layout changed or the request "
                           "was blocked.")
    body = tm.group(1)
    if check:
        check_header(body)

    out = []
    for tr in re.findall(r"<tr[\s\S]*?</tr>", body, re.I):
        tds = re.findall(r"<td[\s\S]*?</td>", tr, re.I)
        if len(tds) < len(EXPECTED):
            continue
        tkm = re.search(r'data-boxover-ticker="([^"]+)"', tr, re.I)
        if not tkm:
            raise CaptureError(
                "a data row has no data-boxover-ticker attribute. The Finviz ticker cell "
                "layout changed. Refusing to fall back to the cell text: that cell holds a "
                "logo fallback letter before the ticker link, so stripping tags "
                "concatenates the first character onto every ticker.")
        values = [strip_tags(d) for d in tds]
        rec = {"asof": asof}
        for i, key in enumerate(KEYS):
            raw = values[i] if i < len(values) else ""
            if key in TEXT:
                rec[key] = raw or None
            elif key in PERCENT:
                rec[key] = _pct(raw)
            elif key in BIG:
                rec[key] = _big(raw)
            elif key in NUMERIC:
                rec[key] = _num(raw)
            else:
                rec[key] = raw or None
        rec["ticker"] = tkm.group(1).strip().upper()
        out.append(rec)
    return out


# --- fetching -----------------------------------------------------------------------------

def fetch(offset: int, sector: str = None, *, timeout: int = 30, opener=None) -> str:
    filt = FILTERS + (",sec_" + sector if sector else "")
    params = urllib.parse.urlencode({"v": VIEW, "f": filt, "c": COLUMNS, "r": offset})
    req = urllib.request.Request(BASE + "?" + params,
                                 headers={"User-Agent": USER_AGENT,
                                          "Accept": "text/html,application/xhtml+xml"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        extra = (" (offsets past %d are refused; this slice is too large to page through)"
                 % OFFSET_CAP) if e.code == 403 and offset > OFFSET_CAP else ""
        raise CaptureError("Finviz returned HTTP %s for r=%d%s%s"
                           % (e.code, offset, " in " + sector if sector else "", extra))
    except urllib.error.URLError as e:
        raise CaptureError("could not reach Finviz for r=%d: %s" % (offset, e.reason))


def fetch_tickers(tickers: list, *, timeout: int = 30, opener=None) -> str:
    """One screener page for named tickers, with no universe filter."""
    params = urllib.parse.urlencode({"v": VIEW, "t": ",".join(tickers), "c": COLUMNS})
    req = urllib.request.Request(BASE + "?" + params,
                                 headers={"User-Agent": USER_AGENT,
                                          "Accept": "text/html,application/xhtml+xml"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise CaptureError("could not fetch held names %s: %s" % (",".join(tickers), e))


def held_tickers(state_path: str) -> list:
    """Names the book holds or is buying, from the state file; [] if it cannot be read."""
    try:
        with open(state_path) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return []
    return sorted(t for t, r in state.items()
                  if isinstance(r, dict) and r.get("status") not in ("closed", None))


# WHY HELD NAMES ARE FETCHED EVEN OUTSIDE THE UNIVERSE. The universe is Finviz's market cap
# over $300M, and the book buys small, cheap companies that sit on that line: BBW closed at a
# 52-week low on 2026-10-19, under $300M, and fell out of that day's snapshot -- so nothing
# checked its exit or its gates. Any held or pending name missing from the universe is now
# fetched by ticker, without the filter, and marked outside_universe: its exit and thesis
# checks keep working, and the rank never offers it as a new buy.
HELD_PAGE = 20


def capture(asof: str, *, fetcher=fetch, delay: float = PAGE_DELAY_S, log=print,
            held: list = (), ticker_fetcher=fetch_tickers) -> dict:
    """Return the snapshot blob, or raise. Writes nothing.

    Walks the universe one sector at a time so no single query needs an offset past the
    1,000-row cap, then checks the union against the unpartitioned total: a sector missing
    entirely would otherwise look like a smaller market rather than a broken capture.
    """
    reported_total = parse_total(fetcher(1))
    log("universe %d names, %d sectors" % (reported_total, len(SECTORS)))

    rows = {}
    per_sector = {}
    checked_header = False
    for sector in SECTORS:
        first = fetcher(1, sector)
        total = parse_total_in_sector(first, sector)
        if total > OFFSET_CAP:
            raise CaptureError(
                "sector %s reports %d names, past the %d-row offset cap. The sector "
                "partition no longer covers the universe; split it further (by market-cap "
                "band) rather than writing a truncated sector."
                % (sector, total, OFFSET_CAP))
        pages = plan_pages(total)
        before = len(rows)
        for i, offset in enumerate(pages):
            html = first if i == 0 else fetcher(offset, sector)
            for rec in parse_page(html, asof, check=not checked_header):
                rec["sector_slice"] = sector
                rows[rec["ticker"]] = rec
            checked_header = True
            if delay and offset != pages[-1]:
                time.sleep(delay)
        got = len(rows) - before
        per_sector[sector] = {"reported": total, "parsed": got}
        log("  %-22s %4d of %4d" % (sector, got, total))
        if got < total * MIN_COVERAGE:
            raise CaptureError("sector %s parsed %d of %d reported names; pages were "
                               "dropped. Refusing to write a snapshot that looks complete "
                               "and is not." % (sector, got, total))

    if len(rows) < MIN_UNIVERSE:
        raise CaptureError("parsed only %d rows against a floor of %d. Refusing to write."
                           % (len(rows), MIN_UNIVERSE))
    if len(rows) < reported_total * MIN_COVERAGE:
        raise CaptureError("parsed %d of the %d names the unpartitioned screen reports. The "
                           "sector list is missing a sector, or a slice came back short."
                           % (len(rows), reported_total))

    missing = [t for t in held if t not in rows]
    outside = []
    for i in range(0, len(missing), HELD_PAGE):
        chunk = missing[i:i + HELD_PAGE]
        try:
            got = parse_page(ticker_fetcher(chunk), asof)
        except CaptureError as e:
            # Never fatal: the universe is complete without them, and the planner already
            # notes a held name missing from the snapshot.
            log("  held names outside the universe not fetched: %s" % e)
            continue
        for rec in got:
            if rec["ticker"] in chunk:
                rec["sector_slice"] = "held"
                rec["outside_universe"] = True
                rows[rec["ticker"]] = rec
                outside.append(rec["ticker"])
    if missing:
        log("  held outside the universe: %s fetched%s"
            % (", ".join(outside) or "none",
               "; not found: " + ", ".join(t for t in missing if t not in outside)
               if len(outside) < len(missing) else ""))

    return {
        "schema": SCHEMA,
        "asof": asof,
        "captured_at": datetime.datetime.now(datetime.timezone.utc)
                               .isoformat(timespec="seconds"),
        "source": "finviz",
        "filters": FILTERS,
        "view": VIEW,
        "partition": "sector",
        "total_reported": reported_total,
        "per_sector": per_sector,
        "held_outside_universe": outside,
        "rows": sorted(rows.values(), key=lambda r: r["ticker"]),
    }


# WHY "ALREADY CAPTURED" CHECKS THE CLOCK, NOT JUST THE FILE. A snapshot is named for the
# day it was taken, but its prices belong to the last session that CLOSED. One taken at 08:53
# ET on 2026-10-05 was named universe_2026-10-05 and held Friday's closing prices; that
# evening's scheduled run saw the file, skipped the capture, and planned on a day-old market
# while reporting the snapshot as 0 days old. So a file only counts as today's capture if it
# was taken after that day's close. Anything earlier is captured again, in place.
MARKET_TZ = "America/New_York"
CLOSE_HOUR = 16                     # NYSE regular close, 16:00 ET


def captured_after_close(path: str, asof: str) -> bool:
    """True if the snapshot at `path` was taken after the close of `asof`."""
    from zoneinfo import ZoneInfo
    try:
        with gzip.open(path, "rt") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    m = re.search(r'"captured_at":\s*"([^"]+)"', head)
    if not m:
        return False                # an undated file proves nothing; recapture it
    try:
        taken = datetime.datetime.fromisoformat(m.group(1))
    except ValueError:
        return False
    close = datetime.datetime.combine(datetime.date.fromisoformat(asof),
                                      datetime.time(CLOSE_HOUR, 0),
                                      tzinfo=ZoneInfo(MARKET_TZ))
    return taken >= close


def write_snapshot(blob: dict, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "universe_%s.json.gz" % blob["asof"])
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt") as fh:
        json.dump(blob, fh, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, path)        # atomic: a reader never sees a half-written snapshot
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Capture today's Finviz universe locally.")
    ap.add_argument("--out-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    ap.add_argument("--date", help="override the asof stamp")
    ap.add_argument("--delay", type=float, default=PAGE_DELAY_S)
    ap.add_argument("--state", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "state_value.json"),
                    help="held and pending names come from here")
    ap.add_argument("--skip-if-present", action="store_true",
                    help="do nothing when this date is already captured")
    a = ap.parse_args(argv)

    asof = a.date or datetime.date.today().isoformat()
    path = os.path.join(a.out_dir, "universe_%s.json.gz" % asof)
    if a.skip_if_present and os.path.exists(path):
        if captured_after_close(path, asof):
            print("%s already captured after the close: %s" % (asof, path))
            return 0
        print("%s exists but was taken before the %s close, so its prices are the previous "
              "session's. Capturing again." % (asof, asof))

    try:
        blob = capture(asof, delay=a.delay, held=held_tickers(a.state))
    except CaptureError as e:
        print("CAPTURE FAILED: %s" % e, file=sys.stderr)
        return 2
    written = write_snapshot(blob, a.out_dir)
    print("%s  %d names  %s" % (asof, len(blob["rows"]), written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
