#!/usr/bin/env python3
"""Insider transactions from Finviz: a daily feed of open-market buys, kept in a ledger.

REPORT-ONLY. Nothing here changes what the agent buys or sells (decided 2026-10-06). The
ledger feeds tags on the web report and the Telegram message, and the backtest in
backtests/insider/ that decides whether it should ever do more.

WHAT COUNTS. Only "Buy" rows -- open-market purchases on Form 4 (code P). Sales are
mostly compensation and diversification and say little; awards and option exercises are
not decisions at all. Proposed sales (Form 144) are intentions, not trades.

TWO SOURCES, ONE PARSER.
  - insidertrading.ashx?tc=1: the latest 200 open-market buys across the market. One request
    a day; the ledger accumulates them so a buy stays visible after it scrolls off.
  - quote.ashx?t=X: one stock's own insider table, about a year deep. Used by the backtest.
Both render rows as <tr class="fv-insider-row ...">. The market page adds a ticker column
whose visible text carries the logo letter ("LLWAY" for LWAY), the same defect the screener
has, so the ticker is read from the data-boxover-ticker attribute, never the text.

DATES. The transaction date carries a year ("Oct 06 '26"); the SEC filing time does not
("Oct 06 08:35 PM"). Its year is the transaction's, or the next one when the filing month
is earlier than the transaction month (a December trade filed in January).
"""

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

from agent_capture import USER_AGENT, strip_tags

MARKET_URL = "https://finviz.com/insidertrading.ashx?tc=1"
QUOTE_URL = "https://finviz.com/quote.ashx?t=%s&p=d"
LEDGER = "insider_buys.json"
RECENT_DAYS = 30                 # a buy is "recent" on the report for this long
SELLING_PCT = -10.0              # Insider Trans at or below this reads as heavy selling

_ROW = re.compile(r'<tr[^>]*class="fv-insider-row[^"]*"[^>]*>(.*?)</tr>', re.S)
_TD = re.compile(r"<td([^>]*)>(.*?)</td>", re.S)
_TICKER = re.compile(r'data-boxover-ticker="([A-Z.\-]+)"')
_MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}


class InsiderError(Exception):
    """The page could not be read as an insider table."""


def _num(s):
    s = (s or "").replace(",", "").strip()
    try:
        return float(s) if s else None
    except ValueError:
        return None


def _tx_date(s: str):
    m = re.match(r"(\w{3}) (\d{2}) '(\d{2})", s.strip())
    if not m or m.group(1) not in _MONTHS:
        return None
    return datetime.date(2000 + int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))


def _filed_date(s: str, tx):
    m = re.match(r"(\w{3}) (\d{2})", s.strip())
    if not m or m.group(1) not in _MONTHS or tx is None:
        return None
    month = _MONTHS[m.group(1)]
    year = tx.year + (1 if month < tx.month else 0)
    return datetime.date(year, month, int(m.group(2)))


def parse_rows(html: str, ticker: str = None) -> list:
    """Every insider row on a Finviz page, as dicts. `ticker` for a single stock's page."""
    out = []
    for body in _ROW.findall(html):
        cells = _TD.findall(body)
        tm = _TICKER.search(body)
        t = (tm.group(1) if tm else ticker)
        texts = [strip_tags(c) for _, c in cells]
        if tm:                         # market page: a leading ticker column
            texts = texts[1:]
        if not t or len(texts) < 9:
            continue
        tx = _tx_date(texts[2])
        out.append({
            "ticker": t.upper(), "insider": texts[0], "role": texts[1],
            "date": tx.isoformat() if tx else None, "kind": texts[3],
            "price": _num(texts[4]), "shares": _num(texts[5]), "value": _num(texts[6]),
            "owned_after": _num(texts[7]),
            "filed": (_filed_date(texts[8], tx) or tx).isoformat() if tx else None,
        })
    return out


def buys(rows: list) -> list:
    return [r for r in rows if r["kind"] == "Buy" and r["date"] and r["shares"]]


def fetch(url: str, *, timeout: int = 30, opener=None) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "text/html,application/xhtml+xml"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        raise InsiderError("could not read %s: %s" % (url, e))


def _key(r: dict) -> str:
    return "|".join(str(r.get(k)) for k in ("ticker", "insider", "date", "shares", "price"))


def load_ledger(path: str) -> list:
    if not os.path.exists(path):
        return []
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def update_ledger(path: str, new: list) -> tuple:
    """Merge buys into the ledger. Returns (ledger, number added)."""
    have = {_key(r): r for r in load_ledger(path)}
    added = 0
    for r in new:
        if _key(r) not in have:
            have[_key(r)] = r
            added += 1
    rows = sorted(have.values(), key=lambda r: (r["date"] or "", r["ticker"]))
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(rows, fh, indent=1)
    os.replace(tmp, path)
    return rows, added


def recent_buys(ledger: list, asof: str, days: int = RECENT_DAYS) -> dict:
    """{ticker: {"n": buys, "insiders": distinct buyers, "value": $, "last": date,
    "roles": [...]}} for buys filed in the `days` before `asof`.

    By filing date, not trade date: a buy is not public until it is filed, and the report
    must not show what nobody could have known that day.
    """
    lo = (datetime.date.fromisoformat(asof) - datetime.timedelta(days=days)).isoformat()
    out = {}
    for r in ledger:
        when = r.get("filed") or r.get("date") or ""
        if not (lo < when <= asof):
            continue
        s = out.setdefault(r["ticker"], {"n": 0, "insiders": set(), "value": 0.0,
                                         "last": "", "roles": set()})
        s["n"] += 1
        s["insiders"].add(r["insider"])
        s["roles"].add(r["role"])
        s["value"] += r.get("value") or 0.0
        s["last"] = max(s["last"], r["date"] or "")
    for s in out.values():
        s["insiders"] = len(s["insiders"])
        s["roles"] = sorted(s["roles"])
    return out


def tag(ticker: str, recent: dict, insider_trans_pct=None) -> str:
    """'insider buy' / 'insiders buying' / 'insiders selling' / '' for one name."""
    r = recent.get(ticker)
    if r:
        return "insiders buying" if r["insiders"] > 1 else "insider buy"
    if insider_trans_pct is not None and insider_trans_pct <= SELLING_PCT:
        return "insiders selling"
    return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Add Finviz's latest insider buys to the ledger.")
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    a = ap.parse_args(argv)
    path = os.path.join(a.snapshot_dir, LEDGER)
    try:
        rows = parse_rows(fetch(MARKET_URL))
    except InsiderError as e:
        # Report-only data: a miss costs a tag for a day, never a run.
        print("insider: %s; ledger unchanged" % e, file=sys.stderr)
        return 0
    if not rows:
        print("insider: the page had no insider rows (layout change?); ledger unchanged",
              file=sys.stderr)
        return 0
    ledger, added = update_ledger(path, buys(rows))
    print("insider: %d buys on the page, %d new, %d in the ledger" % (
        len(buys(rows)), added, len(ledger)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
