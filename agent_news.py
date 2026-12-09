#!/usr/bin/env python3
"""Finviz headlines for the names the book holds or is buying, flagged by keyword.

REPORT-ONLY (decided 2026-10-07). Flags appear on the web page and in Telegram; no rule
reads them. A backtest in backtests/news/ decides whether a red flag should ever veto a
new buy. Selling stays with the two-snapshot thesis-break rule alone.

ONE PAGE, TWO TABLES. A stock's Finviz page carries both its news (about a year of
headlines) and its insider table, so each page read also feeds agent_insider's ledger --
a holding's own insider buys, not only those that reach the market-wide feed.

FLAGS ARE KEYWORDS, NOT JUDGEMENT. The agent is deterministic by design: the planner
decides, a model only carries orders. A headline is flagged when it matches a pattern in
RED or TAKEOVER below -- crude, auditable, and wrong in ways anyone can see. A takeover
headline is its own kind: once a deal is struck the price pins near the offer and a
fair-value exit above it may never fill.

DATES. Rows read "Sep-17-26 07:07AM" or, for later rows on the same day, just "04:15PM";
a bare time takes the date of the row above. Times are US Eastern, as Finviz shows them.
"""

import argparse
import datetime
import json
import os
import re
import sys
import time

import agent_insider as ai
from agent_capture import strip_tags

LEDGER = "news.json"
KEEP_DAYS = 60                  # the ledger forgets headlines older than this
RECENT_DAYS = 14                # a flag shows on the report for this long
FRESH_DAYS = 3                  # an unflagged headline shows only while this fresh
BIG_MOVE_PCT = 5.0              # a day's move this large gets its headlines in Telegram
PAGE_DELAY_S = 1.2

RED = {
    # New shares only. A "secondary" is existing holders selling (TRMD, BIRK, 2026-09);
    # bonds and notes are debt, not dilution (MFC); convertibles can become shares, so stay.
    "offering": r"\b(public|follow-on|registered direct|at-the-market|atm|equity) "
                r"offering\b|\bprices? .{0,40}offering\b|\bdilution\b|\bdilutive\b",
    # Not "dilut": every earnings release says "per diluted share" (NRIM, 2026-10-07).
    "guidance cut": r"\b(cuts?|lowers?|slashes|reduces|withdraws?) .{0,30}(guidance|outlook|"
                    r"forecast)\b|\bguidance cut\b",
    "investigation": r"\b(investigation|subpoena|probe|wells notice)\b",
    "lawsuit": r"\bclass action\b|\bsecurities (fraud|lawsuit)\b|\bshareholder (alert|lawsuit)\b",
    "restatement": r"\brestat(e|es|ed|ement)\b|\bnon-reliance\b",
    "late filing": r"\b(late filing|nt 10-[kq]|notification of late|delay(s|ed)? .{0,20}"
                   r"(10-[kq]|filing|annual report))\b",
    "going concern": r"\bgoing concern\b",
    "exec exit": r"\b(ceo|cfo|chief executive|chief financial)\b.{0,40}\b(resign|depart|"
                 r"step(s|ping)? down|exit|leav(e|es|ing)|terminat|ousted)",
    "dividend cut": r"\b(cuts?|suspends?|eliminates?|slashes|reduces) .{0,20}dividend\b|"
                    r"\bdividend (cut|suspension)\b",
    "bankruptcy": r"\bbankruptcy\b|\bchapter 11\b",
    "delisting": r"\bdelist|\bnon-?compliance\b.{0,40}\blisting\b",
}
TAKEOVER = (r"\b(to be acquired|agrees? to be (acquired|bought)|to be taken private|"
            r"take[- ]private|buyout|tender offer|go(es|ing)? private)\b|"
            r"\bdefinitive (merger )?agreement to be acquired\b")

# Headlines that match a pattern but are not the event. Each entry is a false alarm the
# 2026-10-07 backtest turned up; the test file keeps the real headlines as cases.
NOT_RED = {
    "offering": r"\b(secondary|selling (share|stock)holders?|major shareholder)\b",
    "investigation": r"\bclear(s|ed)?\b|\bno evidence\b|\bconclude[sd]?\b|\bpatent\b",
    "exec exit": r"\bcancels?\b",
}
# Debt, not shares (Manulife's subordinated notes, 2026-09) -- unless convertible.
DEBT = r"\b(notes|bonds|debentures)\b"
NOT_TAKEOVER = (
    # The bidder's side of a deal: Copart's tender offer to acquire ACV (2026-09).
    r"\b(tender offer|offer) to (acquire|purchase|buy)\b|"
    # Debt tenders (Smith & Nephew, 2026-09).
    r"\btender offer for .{0,30}(bonds|notes|debentures)\b|"
    # A deal that is off, or only talked about (PayPal, 2026-08/09; mining pieces).
    # "...weighed a US$1 trillion SK Hynix buyout before backing off" (2026-11-22).
    r"\b(rejects?|abandon(s|ed)?|falls? apart|walks? away|back(s|ed|ing)? off|"
    r"scrap(s|ped)?|talks?|rumou?rs?|"
    r"reportedly|could be|priced for|speculation)\b")
# Market round-ups name many tickers; whatever they say belongs to someone else.
ROUNDUP = (r"\b(pre-?market|after-?hours|midday|stock market) movers\b|\bstocks? (moving|to watch)"
           r"\b|\btop (gainers|losers|movers)\b|\bwall street'?s top analyst calls\b")
# Three or more tickers in a row ("NVDA, AMD, MU, SMCI Slide Overnight", 2026-12-02) is a
# round-up too. Matched on the headline as written: tickers are in capitals.
TICKER_LIST = r"\b[A-Z]{1,5}(?:, ?(?:and )?[A-Z]{1,5}){2,}\b"

_TABLE = re.compile(r'id="news-table"(.*?)</table>', re.S)
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_TD = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_LINK = re.compile(r'<a[^>]*class="tab-link-news"[^>]*>(.*?)</a>', re.S)
_SOURCE = re.compile(r'news-link-right[^>]*>\s*<span>\((.*?)\)</span>', re.S)
_STAMP = re.compile(r"(?:(\w{3})-(\d{2})-(\d{2})\s+)?(\d{1,2}):(\d{2})(AM|PM)")
_MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}


def parse_news(html: str, ticker: str) -> list:
    """[{ticker, when, headline, source}] newest first, `when` as 'YYYY-MM-DDTHH:MM' ET."""
    m = _TABLE.search(html)
    if not m:
        return []
    out, day = [], None
    for body in _ROW.findall(m.group(1)):
        cells = _TD.findall(body)
        link = _LINK.search(body)
        if len(cells) < 2 or not link:
            continue                      # the trailing "Loading..." row has no link
        st = _STAMP.search(strip_tags(cells[0]))
        if not st:
            continue
        mon, dd, yy, hh, mm, ap = st.groups()
        if mon:
            if mon not in _MONTHS:
                continue
            day = datetime.date(2000 + int(yy), _MONTHS[mon], int(dd))
        if day is None:
            continue
        hour = int(hh) % 12 + (12 if ap == "PM" else 0)
        src = _SOURCE.search(body)
        out.append({"ticker": ticker.upper(),
                    "when": "%sT%02d:%s" % (day.isoformat(), hour, mm),
                    "headline": " ".join(strip_tags(link.group(1)).split()),
                    "source": strip_tags(src.group(1)) if src else ""})
    return out


def flags(headline: str, company: str = "", ticker: str = "") -> list:
    """The red-flag kinds a headline matches, plus 'takeover', in a stable order.

    `company` is the name of the stock whose page carried the headline. A tender offer
    reads the same from both sides; when this company is named before the offer it is
    the bidder ("Copart Extends Tender Offer For ACV" on Copart's page) and not a target.

    A stock's page also carries headlines about its customers and suppliers: on
    2026-12-08 SMCI's page had "NVIDIA misses filing deadline as investigation widens",
    and SMCI showed Nvidia's investigation and late filing as its own. So when the
    company is known, a headline that names neither it nor its ticker gets no flags.
    Every flagged headline in the ledger that day that was about the stock named it.
    """
    h = headline.lower()
    if re.search(ROUNDUP, h) or re.search(TICKER_LIST, headline):
        return []
    if company and not names(headline, company, ticker):
        return []
    out = []
    for k, rx in RED.items():
        if not re.search(rx, h) or (k in NOT_RED and re.search(NOT_RED[k], h)):
            continue
        if k == "offering" and re.search(DEBT, h) and "convertible" not in h:
            continue
        out.append(k)
    if re.search(TAKEOVER, h) and not re.search(NOT_TAKEOVER, h):
        name = _first_word(company)
        tender = h.find("tender offer")
        if not (name and tender > 0 and re.search(r"\b%s\b" % re.escape(name), h[:tender])):
            out.append("takeover")
    return out


def names(headline: str, company: str, ticker: str = "") -> bool:
    """Whether the headline names the company: its first word ("Heritage"), its first
    two run together ("Supermicro" for Super Micro Computer) or its ticker in capitals."""
    h = headline.lower()
    words = _words(company)
    keys = words[:1] + (["".join(words[:2])] if len(words) > 1 else [])
    if any(re.search(r"\b%s\b" % re.escape(k), h) for k in keys if k):
        return True
    return bool(ticker) and bool(re.search(r"\b%s\b" % re.escape(ticker.upper()), headline))


def _words(company: str) -> list:
    return [w for w in re.findall(r"[a-z0-9&]+", (company or "").lower())
            if w not in ("the", "inc", "corp", "co", "plc", "ltd")]


def _first_word(company: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9&]+", (company or "").lower())
             if w not in ("the", "inc", "corp", "co", "plc", "ltd")]
    return words[0] if words else ""


def company_name(html: str) -> str:
    """'Heritage Insurance Holdings Inc' from the page title, or ''."""
    m = re.search(r"<title>\s*[A-Z.\-]+ - (.*?) Stock Price", html or "")
    return m.group(1).strip() if m else ""


def load_ledger(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def update_ledger(path: str, items: list, today: str) -> dict:
    """Merge headlines in by (ticker, when, headline); forget anything past KEEP_DAYS."""
    led = load_ledger(path)
    cutoff = (datetime.date.fromisoformat(today)
              - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    for it in items:
        rows = led.setdefault(it["ticker"], [])
        if not any(r["when"] == it["when"] and r["headline"] == it["headline"] for r in rows):
            rows.append(dict(it))
    # Flags are worked out again for every row, so a change to the patterns reaches
    # headlines already in the ledger (the SMCI/Nvidia fix, 2026-12-08).
    for t, rows in led.items():
        for r in rows:
            r["flags"] = flags(r["headline"], r.get("company", ""), t)
    for t in list(led):
        led[t] = sorted((r for r in led[t] if r["when"][:10] >= cutoff),
                        key=lambda r: r["when"], reverse=True)
        if not led[t]:
            del led[t]
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(led, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)
    return led


def summary(led: dict, ticker: str, asof: str) -> dict:
    """{"flags": [...], "flagged": [rows], "latest": row|None, "today": [rows]} for one name.

    Flags from the last RECENT_DAYS; the latest headline only if within FRESH_DAYS; and the
    headlines dated `asof` itself, which explain a big move that day.
    """
    rows = led.get(ticker) or []
    d = datetime.date.fromisoformat(asof)
    lo_flag = (d - datetime.timedelta(days=RECENT_DAYS)).isoformat()
    lo_fresh = (d - datetime.timedelta(days=FRESH_DAYS)).isoformat()
    flagged = [r for r in rows if r.get("flags") and lo_flag <= r["when"][:10] <= asof]
    kinds = []
    for r in flagged:
        kinds += [k for k in r["flags"] if k not in kinds]
    fresh = [r for r in rows if lo_fresh <= r["when"][:10] <= asof]
    return {"flags": kinds, "flagged": flagged, "latest": fresh[0] if fresh else None,
            "today": [r for r in rows if r["when"][:10] == asof]}


def tickers_from_plan(plan: dict) -> list:
    out = {b["ticker"] for b in plan.get("positions") or []}
    out |= {o["ticker"] for o in plan.get("open_buys") or []}
    out |= {i["ticker"] for i in plan.get("items") or [] if i.get("action") == "place_buy"}
    return sorted(out)


def collect(tickers: list, *, fetch=ai.fetch, delay: float = PAGE_DELAY_S, log=print):
    """Read each stock's page once: (headlines, insider buys). A failed page is skipped."""
    news, buys = [], []
    for i, t in enumerate(tickers):
        if i:
            time.sleep(delay)
        try:
            html = fetch(ai.QUOTE_URL % t)
        except ai.InsiderError as e:
            log("news: %s skipped: %s" % (t, e))
            continue
        company = company_name(html)
        news += [dict(r, company=company) for r in parse_news(html, t)]
        buys += ai.buys(ai.parse_rows(html, t))
    return news, buys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Headlines and insider rows for the book's names.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    a = ap.parse_args(argv)
    try:
        with open(a.plan) as fh:
            plan = json.load(fh)
        tickers = tickers_from_plan(plan)
        news, buys = collect(tickers)
        today = plan.get("generated_for") or datetime.date.today().isoformat()
        led = update_ledger(os.path.join(a.snapshot_dir, LEDGER), news, today)
        _, added = ai.update_ledger(os.path.join(a.snapshot_dir, ai.LEDGER), buys)
        flagged = {t: summary(led, t, today)["flags"] for t in tickers}
        flagged = {t: f for t, f in flagged.items() if f}
        print("news: %d names, %d headlines, %d insider buys (%d new)%s"
              % (len(tickers), len(news), len(buys), added,
                 "; flagged " + ", ".join("%s (%s)" % (t, "/".join(f))
                                         for t, f in flagged.items()) if flagged else ""))
    except Exception as e:                  # noqa: BLE001 -- report-only, never a failed run
        print("news: skipped: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
