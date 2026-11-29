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
TICKERS_CACHE = "sec_tickers.json"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK%010d.json"
TICKERS_MAX_AGE_DAYS = 7
KEEP_DAYS = 120                 # the ledger forgets filings older than this
RECENT_DAYS = 45                # a filing is shown and alerted on for this long
REQUEST_DELAY_S = 0.25          # the SEC's ceiling is 10 requests a second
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
    for form, day, acc in zip(rec.get("form") or [], rec.get("filingDate") or [],
                              rec.get("accessionNumber") or []):
        if form in DEAL_FORMS and day >= since:
            out.append({"form": form, "date": day, "accession": acc})
    return sorted(out, key=lambda f: (f["date"], f["form"]), reverse=True)


def load_ledger(path: str) -> dict:
    led = _read(path)
    return led if isinstance(led, dict) else {}


def update_ledger(path: str, found: dict, today: str) -> dict:
    """Merge {ticker: [filing]} into the ledger, dropping filings older than KEEP_DAYS."""
    led = load_ledger(path)
    cut = (datetime.date.fromisoformat(today) - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    for t, fs in found.items():
        seen = {f["accession"]: f for f in led.get(t, [])}
        seen.update({f["accession"]: f for f in fs})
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
    """
    held = {p["ticker"] for p in plan.get("positions") or []}
    held |= {o["ticker"] for o in plan.get("open_buys") or []}
    out = []
    for t in sorted(deals or {}):
        d = deals[t] if isinstance(deals[t], dict) else {}
        if t not in held:
            out.append((t, "no longer held"))
        elif d.get("expires") and str(d["expires"]) < today:
            out.append((t, "deal expired %s" % d["expires"]))
    return out


def stale_text(ticker: str, why: str) -> str:
    return ("%s: deals.json entry is stale (%s). Remove it, or update the offer and expiry "
            "if the deal was extended." % (ticker, why))


def collect(tickers: list, ciks: dict, since: str, *, fetch=fetch_json,
            delay: float = REQUEST_DELAY_S, log=print) -> dict:
    found = {}
    for i, t in enumerate(tickers):
        cik = ciks.get(t.upper())
        if cik is None:
            continue                       # not an SEC filer under this ticker
        if i:
            time.sleep(delay)
        try:
            fs = deal_filings(fetch(SUBMISSIONS_URL % cik), since)
        except (urllib.error.URLError, OSError, ValueError) as e:
            log("filings: %s skipped (%s)" % (t, e))
            continue
        if fs:
            found[t] = fs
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
        found = collect(tickers, ciks, since)
        led = update_ledger(os.path.join(a.snapshot_dir, LEDGER), found, today)
        for t, fs in alerts(led, tickers, load_deals(), today):
            print(alert_text(t, fs))
        print("filings: %d names checked, %d with a recent deal filing"
              % (len(tickers), len(found)))
    except Exception as e:                  # noqa: BLE001 -- advisory; never fail the run
        print("filings: skipped (%s)" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
