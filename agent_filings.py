#!/usr/bin/env python3
"""SEC deal filings for the names the book holds or is buying, read from EDGAR.

REPORT-ONLY (decided 2026-11-11). No rule reads this. Its one job is to tell the owner a
holding may be under a deal, so a deals.json entry can be made: the planner holds a cash
deal's exit just under the offer, but only once the owner has entered the offer (DDI,
2026-11-10, spotted in the news by hand).

WHY EDGAR AND NOT HEADLINES. A tender offer or merger has to be filed, under the target's
own CIK, in forms that exist for nothing else: SC TO-T and SC TO-C (a third party's tender
offer), SC 14D9 (the target's answer to it), SC 13E3 (going private), PREM14A and DEFM14A
(the merger proxy). For DDI, EDGAR listed SC TO-C and SC14D9C on 11-09 and SC 14D9 and SC
13E3 on 11-10. A form is a fact; a headline is a keyword match.

WHAT EACH FILING SAYS (2026-12-02). A filing new to the ledger is also opened: its documents
(the main one and its exhibits) are read as text, once, and stored with it. Plain code pulls
out the expiry date, any per-share price, any count of shares tendered, any sentence about an
extension, and a short excerpt, so the analyst -- which has no tools on purpose -- can tell
what an amendment changed without asking the owner (DDI's 12-02 amendment changed nothing,
and the owner had to look). The extraction is a pattern match, not a reading: a fact it
misses is absent, not false.

RED FLAGS (2026-12-02, report-only). The same feed lists the filings that say a company may
be cheap for a reason: a late annual or quarterly report (NT 10-K, NT 10-Q, NT 20-F), and 8-K
items for a restatement (4.02), an auditor change (4.01), a delisting or listing-rule notice
(3.01) or bankruptcy (1.03), plus an exchange delisting (25-NSE). The last 90 days of those
are kept for the plan's names -- holdings, pending buys and today's new buys -- and shown in
Telegram, the report and the analyst's briefing. No rule reads them; a backtest decides
whether one should. The quality gates already screen out most troubled companies, so hits
should be rare.

WHAT IT CANNOT TELL. EDGAR lists a filing under every company named on it, so a holding
that is the BIDDER shows the same forms as one that is the target. Nor does it read the
offer price or whether the deal is cash. Both are the owner's to read before a deals.json
entry. SC TO-I (an issuer buying back its own shares) is not a deal and is left out.

USER AGENT. The SEC asks automated clients to name themselves in the User-Agent, with a
contact. Set SEC_USER_AGENT in the VM's .env ("name contact@address"); without it a generic
one is sent. The SEC refused "admin@localhost" with a 403 on 2026-11-11 and accepted the
example.com default, but may stop accepting it at any time.
"""

import argparse
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

LEDGER = "filings.json"
FLAGS = "red_flags.json"        # rewritten each run: the plan's names with a red-flag filing
TICKERS_CACHE = "sec_tickers.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK%010d.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/%d/%s/"
TICKERS_MAX_AGE_DAYS = 7
KEEP_DAYS = 120                 # the ledger forgets filings older than this
RECENT_DAYS = 45                # a filing is shown and alerted on for this long
RED_FLAG_DAYS = 90              # a red-flag filing counts for this long
REQUEST_DELAY_S = 0.25          # the SEC's ceiling is 10 requests a second
MAX_READS_PER_RUN = 12          # filings opened per run; the rest wait for the next run
MAX_DOCS_PER_FILING = 4         # the main document and up to three exhibits
MAX_DOC_BYTES = 400_000         # a merger proxy runs to megabytes; the facts are up front
EXCERPT_CHARS = 1200            # the main document's body, cover page skipped
EXHIBIT_EXCERPT_CHARS = 700
DEFAULT_USER_AGENT = "stock-agent-research contact@example.com"

DEAL_FORMS = {
    "SC TO-T": "third-party tender offer",
    "SC TO-T/A": "tender offer amendment",
    "SC TO-C": "tender offer announcement",
    "SC 14D9": "target's response to a tender offer",
    "SC 14D9/A": "target's response, amended",
    "SC14D9C": "target's tender-offer communication",
    "SC 14D1F": "tender offer for a foreign issuer",
    "SC 14D9F": "foreign issuer's response to a tender offer",
    "SC 13E3": "going-private transaction",
    "SC 13E3/A": "going-private transaction, amended",
    "PREM14A": "preliminary merger proxy",
    "DEFM14A": "definitive merger proxy",
    "PREM14C": "preliminary merger information statement",
    "DEFM14C": "definitive merger information statement",
}


RED_FLAG_FORMS = {
    "NT 10-K": "late annual report",
    "NT 10-K/A": "late annual report",
    "NT 10-Q": "late quarterly report",
    "NT 10-Q/A": "late quarterly report",
    "NT 20-F": "late annual report",
    "25-NSE": "exchange delisting",
}
RED_FLAG_ITEMS = {              # 8-K items
    "1.03": "bankruptcy or receivership",
    "3.01": "delisting or listing-rule notice",
    "4.01": "auditor change",
    "4.02": "restatement: past financials not to be relied on",
}


def user_agent() -> str:
    """SEC_USER_AGENT from the environment (systemd), else the repo's .env (a hand run)."""
    ua = (os.environ.get("SEC_USER_AGENT") or "").strip()
    if not ua:
        try:
            import agent_notify
            ua = (agent_notify._dotenv().get("SEC_USER_AGENT") or "").strip()
        except Exception:                   # noqa: BLE001
            ua = ""
    return ua or DEFAULT_USER_AGENT


def fetch_json(url: str, *, opener=None, timeout: float = 20.0):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent(),
                                               "Accept": "application/json"})
    with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_text(url: str, *, opener=None, timeout: float = 30.0) -> str:
    """A document's text: tags, scripts and styles dropped, entities decoded, spaces collapsed."""
    import html
    import re
    req = urllib.request.Request(url, headers={"User-Agent": user_agent()})
    with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
        raw = resp.read(MAX_DOC_BYTES).decode("utf-8", "replace")
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


_MONTHS = ("january february march april may june july august september october november "
           "december").split()


def _iso(month: str, day: str, year: str):
    try:
        return datetime.date(int(year), _MONTHS.index(month.lower()) + 1, int(day)).isoformat()
    except ValueError:
        return None


def _sentence(text: str, start: int, end: int, cap: int = 400) -> str:
    """The sentence around text[start:end], at most `cap` characters."""
    a = max(text.rfind(". ", 0, start) + 2, start - cap // 2, 0)
    b = text.find(". ", end)
    b = min(b + 1 if b >= 0 else len(text), end + cap // 2)
    return text[a:b].strip()


def extract(text: str) -> dict:
    """Facts a deal filing states, by pattern. Only what it finds; nothing is inferred."""
    import re
    months = "|".join(_MONTHS)
    out = {}
    exp = []
    for m in re.finditer(r"(?i)\b(?:will expire|expires|expire at|expire on|expiration time|"
                         r"expiration date)\b.{0,160}?\b(%s)\s+(\d{1,2}),\s+(\d{4})" % months,
                         text):
        d = _iso(*m.groups())
        if d and d not in exp:
            exp.append(d)
    if exp:
        out["expiry_dates"] = exp
    prices = []
    for m in re.finditer(r"(?:US)?\$\s?(\d[\d,]*\.\d{2})\s+(?i:net\s+)?(?i:per)\s+"
                         r"(ADS|American Depositary Share|share|Share|common share|Common Share)",
                         text):
        v = "%s per %s" % (m.group(1), m.group(2))
        if v not in prices:
            prices.append(v)
    if prices:
        out["prices"] = prices[:4]
    tendered = []
    for m in re.finditer(r"(?i)validly tendered and not (?:validly |properly )?withdrawn", text):
        sent = _sentence(text, m.start(), m.end())
        if re.search(r"\b\d{1,3}(?:,\d{3})+\b", sent) and sent not in tendered:
            tendered.append(sent)
    if tendered:
        out["tender_sentences"] = tendered[:2]
    ext = []
    # Done, not hypothetical: "has extended", "was extended", "announced an extension".
    # Boilerplate ("no extension of the Offer shall extend past...") does not match.
    for m in re.finditer(r"(?i)\b(?:has|have|had) (?:been )?extended\b|\bwas extended\b|"
                         r"\bis (?:hereby )?extend(?:ed|ing) the\b|"
                         r"\bannounc\w* (?:an |the )?extension\b", text):
        if re.search(r"(?i)\b(unless|if|until)\b", text[max(0, m.start() - 30):m.start()]):
            continue                       # "unless the offer is extended": the usual caveat
        sent = _sentence(text, m.start(), m.end())
        if not re.search(r"(?i)\boffer\b|\bexpir", sent):
            continue                       # a loan or a lease extended, not the deal
        if sent not in ext:
            ext.append(sent)
    if ext:
        out["extension"] = ext[:2]
    return out


def body_excerpt(text: str, cap: int = EXCERPT_CHARS) -> str:
    """The filing's own words: from where the body starts, past the cover page."""
    import re
    m = re.search(r"This Amendment|amends and supplements|Item 1\b|INTRODUCTION|Introduction",
                  text)
    start = m.start() if m else 0
    return text[start:start + cap].strip()


def read_filing(cik: int, accession: str, primary=None, *, fetch=fetch_json,
                fetch_doc=fetch_text, delay: float = REQUEST_DELAY_S) -> dict:
    """{"facts", "excerpt", "exhibits"} for one filing; raises on a failed fetch."""
    import re
    base = ARCHIVE_URL % (cik, accession.replace("-", ""))
    items = ((fetch(base + "index.json") or {}).get("directory") or {}).get("item") or []
    names = [i.get("name", "") for i in items]
    docs = [n for n in names if n.lower().endswith((".htm", ".html", ".txt"))
            and "index" not in n.lower() and not n.startswith(accession)
            and not re.match(r"(?i)^R\d+\.htm$", n)]       # XBRL viewer pages
    docs.sort(key=lambda n: (n != primary, n))
    facts, excerpt, exhibits = {}, "", []
    for k, n in enumerate(docs[:MAX_DOCS_PER_FILING]):
        time.sleep(delay)
        text = fetch_doc(base + n)
        for key, vals in extract(text).items():
            facts.setdefault(key, [])
            facts[key] += [v for v in vals if v not in facts[key]]
        if k == 0:
            excerpt = body_excerpt(text)
        else:
            exhibits.append({"document": n, "excerpt": text[:EXHIBIT_EXCERPT_CHARS].strip()})
    return {"facts": facts, "excerpt": excerpt, "exhibits": exhibits}


def read_new(led: dict, *, reader=read_filing, limit: int = MAX_READS_PER_RUN,
             today: str = None, log=print) -> int:
    """Open filings in the ledger not yet read, newest first; returns how many were read.
    A failed read is left unread and tried on the next run."""
    todo = sorted(((f["date"], t, f) for t, fs in led.items() for f in fs
                   if "read" not in f and f.get("cik")), key=lambda x: x[0], reverse=True)
    n = 0
    for _, t, f in todo[:limit]:
        try:
            f["read"] = dict(reader(f["cik"], f["accession"], f.get("document")),
                             on=today or datetime.date.today().isoformat())
            n += 1
        except (urllib.error.URLError, OSError, ValueError) as e:
            log("filings: could not read %s %s (%s)" % (t, f["form"], e))
    return n


def _read(path: str):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def cik_map(snapshot_dir: str, today: str, *, fetch=fetch_json) -> dict:
    """{TICKER: cik}, from a cache refreshed weekly; a failed refresh keeps the old cache."""
    path = os.path.join(snapshot_dir, TICKERS_CACHE)
    cache = _read(path) or {}
    fresh = cache.get("fetched") and (datetime.date.fromisoformat(today)
                                      - datetime.date.fromisoformat(cache["fetched"])).days \
        < TICKERS_MAX_AGE_DAYS
    if not fresh:
        try:
            raw = fetch(TICKERS_URL)
            cache = {"fetched": today,
                     "ciks": {v["ticker"].upper(): int(v["cik_str"]) for v in raw.values()}}
            _write(path, cache)
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as e:
            print("filings: ticker map refresh failed (%s); using the cached one" % e,
                  file=sys.stderr)
    return cache.get("ciks") or {}


def deal_filings(submissions: dict, since: str) -> list:
    """Deal-form filings on or after `since`, newest first."""
    rec = ((submissions or {}).get("filings") or {}).get("recent") or {}
    out = []
    docs = rec.get("primaryDocument") or []
    for i, (form, day, acc) in enumerate(zip(rec.get("form") or [], rec.get("filingDate") or [],
                                             rec.get("accessionNumber") or [])):
        if form in DEAL_FORMS and day >= since:
            f = {"form": form, "date": day, "accession": acc}
            if i < len(docs) and docs[i]:
                f["document"] = docs[i]
            out.append(f)
    return sorted(out, key=lambda f: (f["date"], f["form"]), reverse=True)


def red_flag_filings(submissions: dict, since: str) -> list:
    """Red-flag filings on or after `since`, newest first, each with what it means."""
    rec = ((submissions or {}).get("filings") or {}).get("recent") or {}
    items = rec.get("items") or []
    out = []
    for i, (form, day, acc) in enumerate(zip(rec.get("form") or [], rec.get("filingDate") or [],
                                             rec.get("accessionNumber") or [])):
        if day < since:
            continue
        if form in RED_FLAG_FORMS:
            out.append({"form": form, "date": day, "accession": acc,
                        "flag": RED_FLAG_FORMS[form]})
        elif form in ("8-K", "8-K/A"):
            its = [x.strip() for x in str(items[i] if i < len(items) else "").split(",")]
            hits = [x for x in its if x in RED_FLAG_ITEMS]
            if hits:
                out.append({"form": form, "date": day, "accession": acc, "items": hits,
                            "flag": "; ".join(RED_FLAG_ITEMS[x] for x in hits)})
    return sorted(out, key=lambda f: (f["date"], f["form"]), reverse=True)


def write_flags(path: str, flags: dict, today: str) -> None:
    _write(path, {"date": today, "days": RED_FLAG_DAYS, "flags": flags})


def load_flags(snapshot_dir: str, today: str) -> dict:
    """{ticker: [red-flag filing]} written by today's run; {} when today's run wrote none."""
    d = _read(os.path.join(snapshot_dir, FLAGS)) or {}
    return d.get("flags") or {} if d.get("date") == today else {}


def flag_text(ticker: str, fs: list, new_buy: bool = False) -> str:
    what = "; ".join("%s %s (%s)" % ("8-K item " + ", ".join(f["items"]) if f.get("items")
                                     else f["form"], f["date"][5:], f["flag"]) for f in fs[:3])
    return ("%s: red-flag SEC filing -- %s. Report-only%s." % (
        ticker, what, "; a look before the buy fills" if new_buy else ""))


def flag_lines(flags: dict, plan: dict) -> list:
    """One line per plan name with a red-flag filing, today's new buys first."""
    new = {i["ticker"] for i in plan.get("items") or []
           if i.get("action") == "place_buy" and i.get("new_position")}
    new |= {o["ticker"] for o in plan.get("open_buys") or [] if not o.get("held")}
    names = sorted(flags, key=lambda t: (t not in new, t))
    return [flag_text(t, flags[t], t in new) for t in names if flags[t]]


def load_ledger(path: str) -> dict:
    led = _read(path)
    return led if isinstance(led, dict) else {}


def update_ledger(path: str, found: dict, today: str) -> dict:
    """Merge {ticker: [filing]} into the ledger, dropping filings older than KEEP_DAYS."""
    led = load_ledger(path)
    cut = (datetime.date.fromisoformat(today) - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    for t, fs in found.items():
        seen = {f["accession"]: f for f in led.get(t, [])}
        for f in fs:                       # keep what an earlier run read from the filing
            seen[f["accession"]] = dict(seen.get(f["accession"], {}), **f)
        led[t] = sorted(seen.values(), key=lambda f: (f["date"], f["form"]), reverse=True)
    led = {t: [f for f in fs if f["date"] >= cut] for t, fs in led.items()}
    led = {t: fs for t, fs in led.items() if fs}
    _write(path, led)
    return led


def recent(led: dict, ticker: str, today: str) -> list:
    cut = (datetime.date.fromisoformat(today) - datetime.timedelta(days=RECENT_DAYS)).isoformat()
    return [f for f in led.get(ticker, []) if f["date"] >= cut]


def alerts(led: dict, tickers, deals: dict, today: str) -> list:
    """[(ticker, [filing])] for names with a recent deal filing and no deals.json entry."""
    out = []
    for t in sorted(tickers):
        fs = recent(led, t, today)
        if fs and t not in (deals or {}):
            out.append((t, fs))
    return out


def alert_text(ticker: str, fs: list) -> str:
    forms = ", ".join("%s %s" % (f["form"], f["date"][5:]) for f in fs[:3])
    return ("%s: SEC deal filing (%s). If it is a cash deal for %s, add the offer to "
            "deals.json; if %s is the bidder, ignore." % (ticker, forms, ticker, ticker))


def load_deals(path: str = "deals.json") -> dict:
    d = _read(path)
    return d if isinstance(d, dict) else {}


def stale_deals(deals: dict, plan: dict, today: str) -> list:
    """[(ticker, why)] for deals.json entries the owner should remove (2026-11-12).

    An entry is stale when the book no longer holds the name or has a buy working for it
    (the deal exit filled, or it was sold), or when its optional "expires" date (YYYY-MM-DD,
    the tender's expiry) has passed. Left in place, a stale entry would pin a later holding
    of the same name to the old offer. Flagged only; the owner edits the file.

    Since 2026-12-14 an entry also keeps the planner from buying the name, so a name sold
    into its deal exit is NOT stale while its expiry is still ahead: removing it then would
    let the planner buy back a stock pinned to the offer (DDI, 12-17, deal open to 12-18).
    """
    held = {p["ticker"] for p in plan.get("positions") or []}
    held |= {o["ticker"] for o in plan.get("open_buys") or []}
    out = []
    for t in sorted(deals or {}):
        d = deals[t] if isinstance(deals[t], dict) else {}
        open_deal = bool(d.get("expires")) and str(d["expires"]) >= today
        if t not in held and not open_deal:
            out.append((t, "no longer held"))
        elif d.get("expires") and str(d["expires"]) < today:
            out.append((t, "deal expired %s" % d["expires"]))
    return out


def stale_text(ticker: str, why: str) -> str:
    return ("%s: deals.json entry is stale (%s). Remove it, or update the offer and expiry "
            "if the deal was extended." % (ticker, why))


def collect(tickers: list, ciks: dict, since: str, *, fetch=fetch_json,
            delay: float = REQUEST_DELAY_S, log=print, flags: dict = None,
            flags_since: str = None) -> dict:
    """{ticker: [deal filing]}; also fills `flags` with red-flag filings since `flags_since`,
    read from the same feed."""
    found = {}
    for i, t in enumerate(tickers):
        cik = ciks.get(t.upper())
        if cik is None:
            continue                       # not an SEC filer under this ticker
        if i:
            time.sleep(delay)
        try:
            subs = fetch(SUBMISSIONS_URL % cik)
            fs = deal_filings(subs, since)
        except (urllib.error.URLError, OSError, ValueError) as e:
            log("filings: %s skipped (%s)" % (t, e))
            continue
        if flags is not None:
            rf = red_flag_filings(subs, flags_since or since)
            if rf:
                flags[t] = rf
        if fs:
            found[t] = [dict(f, cik=cik) for f in fs]
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SEC deal filings for the book's names.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    a = ap.parse_args(argv)
    try:
        import agent_news
        plan = _read(a.plan) or {}
        today = plan.get("generated_for") or datetime.date.today().isoformat()
        tickers = agent_news.tickers_from_plan(plan)
        since = (datetime.date.fromisoformat(today)
                 - datetime.timedelta(days=RECENT_DAYS)).isoformat()
        ciks = cik_map(a.snapshot_dir, today)
        if not ciks:
            print("filings: no SEC ticker map (EDGAR refused or unreachable; set "
                  "SEC_USER_AGENT in .env); nothing checked", file=sys.stderr)
            return 0
        flags = {}
        flags_since = (datetime.date.fromisoformat(today)
                       - datetime.timedelta(days=RED_FLAG_DAYS)).isoformat()
        found = collect(tickers, ciks, since, flags=flags, flags_since=flags_since)
        write_flags(os.path.join(a.snapshot_dir, FLAGS), flags, today)
        for line in flag_lines(flags, plan):
            print(line)
        path = os.path.join(a.snapshot_dir, LEDGER)
        led = update_ledger(path, found, today)
        if read_new(led, today=today):
            _write(path, led)
        for t, fs in alerts(led, tickers, load_deals(), today):
            print(alert_text(t, fs))
        print("filings: %d names checked, %d with a recent deal filing, %d with a red flag"
              % (len(tickers), len(found), len(flags)))
    except Exception as e:                  # noqa: BLE001 -- advisory; never fail the run
        print("filings: skipped (%s)" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
