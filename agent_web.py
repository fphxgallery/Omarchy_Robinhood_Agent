#!/usr/bin/env python3
"""Render the value book as a web page, and keep the history it charts.

WHY A STATIC PAGE. The report is regenerated at the end of every run and written to one
directory that a plain file server publishes. Nothing that serves the page can reach the
broker, read the state file, or run code: the web process sees exactly one HTML file. A
report that could act would be a report you would hesitate to leave reachable, even on a
home network.

WHY NO EXTERNAL SCRIPTS. Charts are SVG drawn here, styles are inline, and the page loads
nothing from anywhere else. It is served on a LAN and should render with the internet down,
and a page that pulls a charting library from a CDN is one outage away from being blank.

HISTORY. One line per run date in history.jsonl -- account value, cost, equity, unrealized,
value at fair, the plan's verdict. A re-run on the same date replaces that date's line
rather than adding one, because the 2026-10-05 re-run after a bad snapshot is the same
trading day and charting it twice would invent a second data point.

LIKE THE NOTIFIER, IT NEVER FAILS THE RUN. Rendering is the last, least important step;
every error is reported and swallowed, and main() returns 0.
"""

import argparse
import datetime
import glob
import html
import json
import os
import re
import sys

DEFAULT_RUNS = os.path.expanduser("~/stock_agent_runs")
try:
    from agent_value import SLOTS as SLOT_COUNT     # one source of truth for the book's size
except Exception:                                   # noqa: BLE001 -- the page must render
    SLOT_COUNT = 10
# What the book is measured against: the market, and the style it fishes in (Russell 2000
# Value). Closes come from the fetch step's benchmarks_<date>.json.
BENCHMARKS = ("SPY", "IWN")
# A day's cash move that fills do not explain is a deposit or withdrawal when it is at least
# this large, and is taken out of the return. Smaller residues are dividends and interest,
# which are return: shown as income, never removed. Raised from $25 on 2026-11-09, when a
# $151.50 VISN special dividend was reported as a deposit; every real deposit so far has
# been $1,700 or more.
FLOW_MIN = 500.0
INCOME_MIN = 1.0


# --- history --------------------------------------------------------------------------------

def history_row(plan: dict, bench: dict = None, flow: float = 0.0,
                income: float = 0.0) -> dict:
    """The day's numbers, from the plan's positions block, plus benchmark closes."""
    book = [b for b in plan.get("positions") or [] if b.get("in_snapshot", True)]
    equity = sum(b["shares"] * b["price"] for b in book)
    cost = sum(b["shares"] * (b.get("avg_price") or 0) for b in book)
    # No fair value (no usable P/E): counted at its price, adding no runway either way.
    fair = sum(b["shares"] * (b["fair"] if b.get("fair") is not None else b["price"])
               for b in book)
    return {
        "date": plan.get("generated_for"),
        "snapshot": plan.get("snapshot"),
        "account_value": round(plan.get("account_value", 0), 2),
        "cash": round(plan.get("cash", 0), 2),
        "equity": round(equity, 2),
        "cost": round(cost, 2),
        "unrealized": round(equity - cost, 2),
        "fair_value": round(fair, 2),
        "upside_pct": round((fair / equity - 1) * 100, 2) if equity else None,
        "positions": len(plan.get("positions") or []),
        "items": len(plan.get("items") or []),
        "refused": bool(plan.get("refusals")),
        "bench": dict(bench or {}),
        "flow": round(flow, 2),
        "income": round(income, 2),
        "impact": impact(plan),
    }


def bench_closes(payload: dict, day: str = None) -> dict:
    """{symbol: close on `day`} from a get_equity_quotes payload; {} if unusable.

    At 16:45 ET the broker's "official close" is often still the previous session's -- on
    2026-10-06 it said 10-05 -- while the last regular-session trade (15:59:59 ET) is
    today's close. So: the official close if it is dated `day`, else the last trade if it
    printed on `day`, else nothing. A stale close would put yesterday's benchmark next to
    today's book and misstate both days.

    The name comes from the result itself, then its quote. On 2026-12-07 the broker
    labelled IWN's close block "SPY", and taking the name from there wrote IWN's price
    over SPY's; a close block whose own label disagrees is now ignored.
    """
    out = {}
    for r in ((payload or {}).get("data") or payload or {}).get("results") or []:
        c, q = r.get("close") or {}, r.get("quote") or {}
        sym = r.get("symbol") or q.get("symbol") or c.get("symbol")
        if sym not in BENCHMARKS:
            continue
        if c.get("symbol") and c["symbol"] != sym:
            c = {}
        price = None
        if c.get("price") and (day is None or c.get("date") == day):
            price = c["price"]
        elif day and q.get("last_trade_price") and (
                q.get("venue_last_trade_time") or "")[:10] == day:
            price = q["last_trade_price"]
        try:
            if price:
                out[sym] = float(price)
        except ValueError:
            continue
    return out


def detect_flow(prev: dict, plan: dict, fills: dict) -> float:
    """A deposit (+) or withdrawal (-) since the previous row, or 0.

    Cash should move only by fills. Whatever is left after taking them out is money that
    came in or went out from outside -- unless it is small, which is dividends.
    """
    residue = cash_residue(prev, plan, fills)
    return residue if abs(residue) >= FLOW_MIN else 0.0


def cash_note(row: dict) -> str:
    """'$2,200 deposited today' / '+$152 dividends or other income today' / ''."""
    flow, income = (row or {}).get("flow") or 0, (row or {}).get("income") or 0
    parts = []
    if flow:
        parts.append("%s %s today" % (_dollars(abs(flow)), "deposited" if flow > 0 else "withdrawn"))
    if income:
        parts.append("%s%s dividends or other income today"
                     % ("+" if income > 0 else "-", _dollars(abs(income))))
    return " \u00b7 ".join(parts)


def detect_income(prev: dict, plan: dict, fills: dict) -> float:
    """Dividends, interest and fees since the previous row: the residue too small to be a
    deposit. Part of the return, so it is reported, not taken out."""
    residue = cash_residue(prev, plan, fills)
    return residue if INCOME_MIN <= abs(residue) < FLOW_MIN else 0.0


def cash_residue(prev: dict, plan: dict, fills: dict) -> float:
    """The cash change since the previous row that fills do not explain."""
    if not prev or prev.get("cash") is None or plan.get("cash") is None:
        return 0.0
    lo, hi = prev.get("date") or "", plan.get("generated_for") or ""
    traded = 0.0
    for o in ((fills or {}).get("data") or fills or {}).get("orders") or []:
        day = (o.get("last_transaction_at") or o.get("created_at") or "")[:10]
        if not (lo < day <= hi):
            continue
        try:
            amt = float(o.get("cumulative_quantity") or 0) * float(o.get("average_price") or 0)
        except ValueError:
            continue
        traded += amt if o.get("side") == "sell" else -amt
    return round((plan["cash"] - prev["cash"]) - traded, 2)


def performance(rows: list) -> dict:
    """Book and benchmark returns from the first row that has benchmark closes.

    The book's return is chained day to day with deposits taken out (time-weighted), so
    adding money does not read as gains. Returns {} until there are two such rows.
    """
    rows = [r for r in rows if r.get("account_value") and
            all((r.get("bench") or {}).get(b) for b in BENCHMARKS)]
    if len(rows) < 2:
        return {}
    index = [100.0]
    for prev, cur in zip(rows, rows[1:]):
        index.append(index[-1] * (cur["account_value"] - (cur.get("flow") or 0.0))
                     / prev["account_value"])
    series = {"Book": index}
    for b in BENCHMARKS:
        base = rows[0]["bench"][b]
        series[b] = [r["bench"][b] / base * 100.0 for r in rows]
    return {"start": rows[0]["date"], "end": rows[-1]["date"],
            "dates": [r["date"] for r in rows],
            "reconstructed_until": max((r["date"] for r in rows if r.get("reconstructed")),
                                       default=None),
            "series": series,
            "pct": {k: round(v[-1] - 100.0, 2) for k, v in series.items()}}


def load_history(path: str) -> list:
    if not os.path.exists(path):
        return []
    out = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue               # one bad line must not blank the whole chart
    return out


def record_history(path: str, plan: dict, bench: dict = None, fills: dict = None) -> list:
    """Upsert today's row by date; returns the history, oldest first.

    A re-render without the run's inputs must not erase what the run recorded: on
    2026-10-12 a run that stopped at its first step re-rendered from Friday's plan with no
    benchmark or fills file, which blanked Friday's SPY/IWN closes and booked Friday's buys
    as a $951 withdrawal. So an existing row keeps its closes when none are given, and its
    flow when no fills are given.
    """
    day = plan.get("generated_for")
    history = load_history(path)
    old = next((r for r in history if r.get("date") == day), None)
    rows = [r for r in history if r.get("date") != day]
    earlier = [r for r in rows if (r.get("date") or "") < (day or "")]
    prev = max(earlier, key=lambda r: r["date"]) if earlier else None
    keep = old and fills is None
    flow = (old.get("flow") or 0.0) if keep else detect_flow(prev, plan, fills)
    income = (old.get("income") or 0.0) if keep else detect_income(prev, plan, fills)
    row = history_row(plan, bench if bench or not old else old.get("bench"), flow, income)
    rows.append(row)
    rows.sort(key=lambda r: r.get("date") or "")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return rows


# --- run log ----------------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def recent_runs(runs_dir: str, limit: int = 6) -> list:
    """[{date, start, outcome, detail}] newest first, read from each day's run.log."""
    runs = []
    for log in sorted(glob.glob(os.path.join(runs_dir, "20*", "run.log"))):
        date = os.path.basename(os.path.dirname(log))
        with open(log, errors="replace") as fh:
            text = _ANSI.sub("", fh.read())
        blocks = re.split(r"\n(?=\S+\s+\S*\s*value book \d{4}-\d{2}-\d{2})", "\n" + text)
        for b in blocks:
            m = re.search(r"^(\d\d:\d\d:\d\d)\s+\S*\s*value book", b.strip(), re.M)
            if not m:
                continue
            failed = re.search(r"(\w+) failed with rc=\d+", b)
            done = re.search(r"done in ([^\n]+)", b)
            planned = re.search(r"(\d+) item\(s\)", b)
            if failed:
                outcome, detail = "failed", "%s failed" % failed.group(1)
            # Runs that stop by design before doing anything leave no "done" line: a
            # holiday read as "running" for good (2026-11-26, Thanksgiving).
            elif "is not a market day" in b:
                outcome, detail = "ok", "market closed · nothing to do"
            elif "HALT present" in b:
                outcome, detail = "refused", "HALT file present · nothing done"
            elif "REFUSED" in b:
                outcome, detail = "refused", "plan refused"
            elif done:
                n = int(planned.group(1)) if planned else 0
                outcome = "ok"
                detail = ("%d order%s planned" % (n, "" if n == 1 else "s")
                          if n else "nothing to do") + " · " + done.group(1).strip()
            else:
                outcome, detail = "running", "in progress"
            runs.append({"date": date, "start": m.group(1), "outcome": outcome,
                         "detail": detail, "start_et": to_et(date, m.group(1))})
    runs.sort(key=lambda r: (r["date"], r["start"]), reverse=True)
    return runs[:limit]


# --- rendering ----------------------------------------------------------------------------------

MARKET_TZ = "America/New_York"


def to_et(date: str, hms: str, local_tz=None) -> str:
    """'HH:MM ET' for a run-log time written in the host's local zone.

    The VM runs America/Phoenix, which has no DST, so a local 13:46 is 16:46 Eastern in
    October and 15:46 in December. Everything on this page is about the market, so every
    time is shown in the market's zone rather than the host's.
    """
    from zoneinfo import ZoneInfo
    try:
        t = datetime.datetime.fromisoformat("%sT%s" % (date, hms))
    except ValueError:
        return hms[:5]
    t = t.replace(tzinfo=local_tz) if local_tz else t.astimezone()
    return t.astimezone(ZoneInfo(MARKET_TZ)).strftime("%H:%M")


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _money(v, signed=False) -> str:
    sign = ("+" if v > 0 else "−" if v < 0 else "") if signed else ("−" if v < 0 else "")
    return "%s$%s" % (sign, "{:,.2f}".format(abs(v)))


def _pct(v, d=1) -> str:
    return "%s%s%%" % ("+" if v > 0 else "−" if v < 0 else "", ("{:.%df}" % d).format(abs(v)))


def verdict(plan: dict, failed: bool = False, live: bool = False) -> str:
    if failed:
        return "Last run failed"
    if plan.get("refusals"):
        return "Plan refused"
    items = plan.get("items") or []
    if not items:
        return "Nothing to do"
    n = len(items)
    word = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five"}.get(n, str(n))
    if all(i["action"] == "place_buy" for i in items):
        noun = "buy" if n == 1 else "buys"
    elif all(i["action"] == "place_sell" for i in items):
        noun = "sale" if n == 1 else "sales"
    else:
        noun = "order" if n == 1 else "orders"
    return "%s %s %s" % (word, noun, "placed" if live else "planned")


def run_count(plan: dict, failed: bool = False) -> str:
    """verdict() short enough for the dashboard's tile on a phone: "2 orders"."""
    if failed:
        return "Failed"
    if plan.get("refusals"):
        return "Refused"
    n = len(plan.get("items") or [])
    return "%d order%s" % (n, "" if n == 1 else "s") if n else "No orders"


def run_mix(items: list, live: bool = False) -> str:
    """What those orders were: "1 cancel · 1 sell", buys by name when there are few."""
    n = lambda a: sum(1 for i in items if i["action"] == a)
    buys = [i["ticker"] for i in items if i["action"] == "place_buy"]
    parts = ["%d %s%s" % (c, w, "" if c == 1 else "s")
             for c, w in ((n("cancel"), "cancel"), (n("place_sell"), "sell")) if c]
    if buys:
        parts.append("buy " + ", ".join(buys) if len(buys) <= 3 else "%d buys" % len(buys))
    if not parts:
        return "nothing to do"
    return " · ".join(parts) + ("" if live else " (planned)")


def insider_tags(plan: dict, snapshot_dir: str) -> dict:
    """{ticker: tag} for holdings and today's buys. Report-only; never raises.

    A tag says insiders bought in the last 30 days (from the ledger agent_insider keeps),
    or, failing that, that they cut their holdings by 10%+ over six months.
    """
    try:
        import agent_insider as ai
        recent = ai.recent_buys(ai.load_ledger(os.path.join(snapshot_dir, ai.LEDGER)),
                                plan.get("generated_for") or "")
        names = {b["ticker"]: b.get("insider_trans_pct") for b in plan.get("positions") or []}
        for it in plan.get("items") or []:
            if it.get("action") == "place_buy":
                names.setdefault(it["ticker"], it.get("insider_trans_pct"))
        tags = {t: ai.tag(t, recent, trans) for t, trans in names.items()}
        return {t: g for t, g in tags.items() if g}
    except Exception:                        # noqa: BLE001 -- a tag is never worth a page
        return {}


def deal_alerts(plan: dict, snapshot_dir: str) -> list:
    """[(ticker, filings)] with a recent SEC deal filing and no deals.json entry; never raises."""
    try:
        import agent_filings as af
        import agent_news
        led = af.load_ledger(os.path.join(snapshot_dir, af.LEDGER))
        return af.alerts(led, agent_news.tickers_from_plan(plan), af.load_deals(),
                         plan.get("generated_for") or datetime.date.today().isoformat())
    except Exception:                       # noqa: BLE001
        return []


def red_flags(plan: dict, snapshot_dir: str) -> dict:
    """{ticker: [red-flag SEC filing]} for the plan's names, from today's run; never raises."""
    try:
        import agent_filings as af
        return af.load_flags(snapshot_dir, plan.get("generated_for") or "")
    except Exception:                       # noqa: BLE001
        return {}


def news_by_ticker(plan: dict, snapshot_dir: str) -> dict:
    """{ticker: agent_news.summary} for the plan's names. Report-only; never raises."""
    try:
        import agent_news
        led = agent_news.load_ledger(os.path.join(snapshot_dir, agent_news.LEDGER))
        day = plan.get("generated_for") or ""
        return {t: agent_news.summary(led, t, day) for t in agent_news.tickers_from_plan(plan)}
    except Exception:                        # noqa: BLE001
        return {}


def _flag_html(kinds: list) -> str:
    return "".join(' <span class="itag %s">%s</span>'
                   % ("take" if k == "takeover" else "red", _e(k)) for k in kinds)


def _tag_html(tag: str) -> str:
    if not tag:
        return ""
    return ' <span class="itag %s">%s</span>' % ("sell" if "selling" in tag else "buy", _e(tag))


def shared_industries(book: list) -> list:
    """[(industry group, [tickers])] for every group the book holds more than once."""
    groups = {}
    for b in book:
        g = b.get("industry_group") or b.get("industry")
        if g and b.get("in_snapshot", True):
            groups.setdefault(g, []).append(b["ticker"])
    return sorted((g, sorted(ts)) for g, ts in groups.items() if len(ts) > 1)


def working_buys(plan: dict, live: bool) -> list:
    """[{ticker, shares, price, held, today}] -- every buy waiting to fill.

    Earlier runs' buys come from the plan's open_buys; today's are its items, which are
    working at the broker once a live run has sent them. A dry run's items were never sent.
    """
    out = [dict(o, today=False) for o in plan.get("open_buys") or []]
    if live and not plan.get("refusals"):
        have = {(o["ticker"], o["price"]) for o in out}
        held = {b["ticker"] for b in plan.get("positions") or []}
        for it in plan.get("items") or []:
            if it["action"] == "place_buy" and (it["ticker"], it["limit_price"]) not in have:
                out.append({"ticker": it["ticker"], "shares": it["shares"],
                            "price": it["limit_price"], "held": it["ticker"] in held,
                            "sector": it.get("sector"), "today": True})
    return sorted(out, key=lambda o: o["ticker"])


_ROOM = re.compile(r"^(\w+): actionable, but [\d.]+ of room buys no whole share")
_SMALL = re.compile(r"^(\w+): top-up of \d+ sh \([\d.]+\) is under")
_WORKING = re.compile(r"^(\w+): an open buy order already reserves")
_PARKED = re.compile(r"^(\w+): [\d.]+ of slot room unused, but the price")


def today_notes(plan: dict) -> list:
    """The plan's notes, with the daily routine folded into one line per kind.

    Room-under-a-share, buy-already-working and price-above-buy-below repeat every day and
    say the same thing per name; everything else -- thesis breaks, empty slots, warnings --
    is shown whole, urgent first.
    """
    groups = {"room": [], "working": [], "parked": [], "small": []}
    rest = []
    for n in plan.get("notes") or []:
        for kind, rx in (("room", _ROOM), ("working", _WORKING), ("parked", _PARKED),
                         ("small", _SMALL)):
            m = rx.match(n)
            if m:
                groups[kind].append(m.group(1))
                break
        else:
            rest.append(n)
    urgent = [n for n in rest if any(k in n for k in ("THESIS BREAK",
                                                       "SLOT EMPTY", "not in the", "ESTIMATE CUT"))]
    out = [("urgent", n) for n in urgent] + [("", n) for n in rest if n not in urgent]
    for kind, label in (("room", "slot room under one share"),
                        ("working", "buy already working"),
                        ("parked", "above buy-below, room parked"),
                        ("small", "top-up under 10% of a slot, skipped")):
        if groups[kind]:
            out.append(("", "%s: %s" % (", ".join(groups[kind]), label)))
    return out


def _short_day(when: str) -> str:
    try:
        return datetime.date.fromisoformat(when[:10]).strftime("%b %-d")
    except ValueError:
        return when[:10]


def _dollars(v) -> str:
    return "%s$%s" % ("−" if v < 0 else "", "{:,.0f}".format(abs(v)))


def moves(book: list) -> list:
    """[{ticker, dollars, pct}] for today's price change of each holding, best first."""
    out = []
    for b in book or []:
        chg, p = b.get("change_pct"), b.get("price")
        if chg is None or not p or chg <= -100:
            continue
        out.append({"ticker": b["ticker"], "pct": round(chg, 2),
                    "dollars": round((b.get("shares") or 0) * p * chg / (100.0 + chg), 2)})
    return sorted(out, key=lambda m: (-m["dollars"], m["ticker"]))


def movers_card(plan: dict) -> str:
    """Today's price moves in dollars, best to worst, the bar against the largest one."""
    ms = moves(plan.get("positions"))
    if not ms:
        return ""
    top = max(abs(m["dollars"]) for m in ms) or 1.0
    rows = []
    for m in ms:
        w, up = abs(m["dollars"]) / top * 50, m["dollars"] >= 0
        rows.append('<tr><td><b>%s</b></td><td class="num muted">%s</td><td class="mb"><div>'
                    '<i class="z"></i><i style="left:%.1f%%;width:%.1f%%;background:var(--%s)">'
                    '</i></div></td><td class="num %s">%s</td></tr>'
                    % (_e(m["ticker"]), _pct(m["pct"]), 50 if up else 50 - w, w,
                       "up" if up else "down", "pos" if up else "neg",
                       _money(m["dollars"], True)))
    n_up = sum(1 for m in ms if m["dollars"] > 0)
    n_dn = sum(1 for m in ms if m["dollars"] < 0)
    return ('<div class="card mvc"><h3>Movers<span title="price change on the day times the '
            'shares held">%s · %d up · %d down</span></h3><table class="movers">%s</table></div>'
            % (_e(_long_date(plan.get("generated_for"))[:-6]), n_up, n_dn, "".join(rows)))


PERIODS = (("1d", "1D", 1), ("1w", "1W", 5), ("1m", "1M", 21))   # runs back, as on the chart


def period_changes(plan: dict, history: list) -> list:
    """The account's change over each of PERIODS, deposits and withdrawals taken out:
    [{key, label, dollars, pct, bench: {SPY: pct}, since}]. The percent is chained day to
    day like the chart's, so the two agree; a history shorter than the period starts at its
    first run, as the chart does. [] until there are two runs."""
    day = plan.get("generated_for") or ""
    if not plan.get("account_value"):
        return []
    today = next((r for r in history if r.get("date") == day), {})
    rows = sorted((r for r in history if r.get("account_value") and (r.get("date") or "") < day),
                  key=lambda r: r["date"])
    if not rows:
        return []
    rows.append(dict(today, date=day, account_value=plan["account_value"]))
    out = []
    for key, label, back in PERIODS:
        span = rows[-1 - back:]
        first, last, growth = span[0], span[-1], 1.0
        for prev, cur in zip(span, span[1:]):
            growth *= (cur["account_value"] - (cur.get("flow") or 0)) / prev["account_value"]
        bench = {}
        for b in BENCHMARKS:
            was, now = ((r.get("bench") or {}).get(b) for r in (first, last))
            if was and now:
                bench[b] = (now / was - 1) * 100
        out.append({"key": key, "label": label, "since": first["date"], "bench": bench,
                    "dollars": last["account_value"] - first["account_value"]
                    - sum(r.get("flow") or 0 for r in span[1:]),
                    "pct": (growth - 1) * 100})
    return out


def impact(plan: dict) -> dict:
    """The holding that moved the book most today: {ticker, dollars, pct} or {}.

    Its dollar move is shares x today's price change, from the snapshot's change_pct.
    Stored with the day's history row for the chart's tooltip.
    """
    return max(moves(plan.get("positions")), key=lambda m: abs(m["dollars"]), default={})


def chart_data(history: list) -> dict:
    """The chart's series for the inline script: the book chained day to day without
    deposits (performance()), the two benchmarks' closes, and the tooltip's text per day."""
    perf = performance(history)
    if not perf:
        return {}
    rows = [r for r in history if r.get("account_value") and
            all((r.get("bench") or {}).get(b) for b in BENCHMARKS)]
    out = {"dates": [], "labels": [], "book": perf["series"]["Book"],
           "spy": [r["bench"]["SPY"] for r in rows], "iwn": [r["bench"]["IWN"] for r in rows],
           "value": [], "change": [], "flow": [], "impact": [], "rebuilt": []}
    prev = None
    for r in rows:
        out["dates"].append(r["date"])
        out["labels"].append(_long_date(r["date"]))
        out["value"].append(_money(r["account_value"]))
        flow = r.get("flow") or 0
        chg = (r["account_value"] - flow - prev["account_value"]) if prev else None
        out["change"].append("%s (%s)" % (_money(chg, True), _pct(chg / prev["account_value"]
                                                                   * 100, 2))
                             if prev and chg is not None else "")
        out["flow"].append(("Deposit %s" % _money(flow, True)) if flow > 0 else
                           ("Withdrawal %s" % _money(flow, True)) if flow < 0 else "")
        im = r.get("impact") or {}
        out["impact"].append("%s %s (%s)" % (im["ticker"], _money(im["dollars"], True),
                                             _pct(im["pct"])) if im else "")
        out["rebuilt"].append(bool(r.get("reconstructed")))
        prev = r
    return out


def chart_card(history: list) -> str:
    """Performance: return since the start of the range for the book, SPY and IWN, with the
    gap to one benchmark shaded green (ahead) or red (behind); the switch picks which.
    The legend in the header carries each line's return and follows the range buttons."""
    data = chart_data(history)
    if not data:
        return ('<div class="card"><h3>Performance</h3><p class="muted">The chart starts '
                'once two runs have benchmark closes.</p></div>')
    payload = json.dumps(data).replace("</", "<\\/")
    legend = ""
    for k, name, color, h in (("book", "RH Agent", "--agent", 3), ("spy", "SPY", "--s6", 2),
                              ("iwn", "IWN", "--s4", 2)):
        v = (data[k][-1] / data[k][0] - 1) * 100
        legend += ('<span><i style="background:var(%s);height:%dpx"></i>%s <b id="lg-%s" '
                   'class="%s">%s</b></span>' % (color, h, name, k, "pos" if v >= 0 else "neg",
                                                 _pct(v, 1)))
    return ('<div class="card chart-card"><h3><span class="ptitle" title="return from the start '
            'of the range; deposits excluded">Performance<span class="plg">%s</span></span>'
            '<span class="ctl"><span class="vsbtn"><button data-vs="iwn" class="on">vs IWN</button>'
            '<button data-vs="spy">vs SPY</button></span><span class="range">'
            '<button data-r="1w">1W</button><button data-r="1m">1M</button>'
            '<button data-r="all" class="on">ALL</button></span></span></h3>'
            '<div class="chart"><div id="chart"><p class="muted">Loading chart…</p></div>'
            '<div class="tip" id="tip"></div></div>'
            '<script type="application/json" id="chart-data">%s</script></div>' % (legend, payload))


SECTOR_COLORS = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8", "--s9",
                 "--s10", "--s11"]


def account_card(plan: dict, history: list, book: list, committed: float) -> str:
    acct = plan.get("account_value") or 0.0
    cash = plan.get("cash") or 0.0
    sectors = {}
    for b in book:
        sectors[b.get("sector") or "Other"] = sectors.get(b.get("sector") or "Other", 0.0) + \
            (b.get("shares") or 0) * (b.get("price") or 0)
    parts = [(s, v, "var(%s)" % SECTOR_COLORS[i % len(SECTOR_COLORS)])
             for i, (s, v) in enumerate(sorted(sectors.items(), key=lambda kv: -kv[1]))]
    if committed:
        parts.append(("Buys pending", committed,
                      "repeating-linear-gradient(135deg,var(--warn) 0 3px,var(--warn-bg) 3px 6px)"))
    parts.append(("Cash", max(0.0, cash - committed),
                  "repeating-linear-gradient(135deg,var(--up) 0 3px,var(--up-bg) 3px 6px)"))
    total = sum(v for _, v, _ in parts) or 1.0
    bar = "".join('<span style="flex:%.4f;background:%s" title="%s %.0f%%"></span>'
                  % (v / total, c, _e(s), v / total * 100) for s, v, c in parts if v > 0)
    legend = "".join('<tr><td><span class="sw" style="background:%s"></span>%s</td>'
                     '<td class="num muted">%.0f%%</td><td class="num">%s</td></tr>'
                     % (c, _e(s), v / total * 100, _dollars(v)) for s, v, c in parts if v > 0)
    changes = period_changes(plan, history)
    pick = "".join('<button data-p="%s" aria-pressed="%s"%s>%s</button>'
                   % (c["key"], "false" if n else "true", "" if n else ' class="on"', c["label"])
                   for n, c in enumerate(changes))
    pick = '<span class="period" role="group" aria-label="Period">%s</span>' % pick if pick else ""
    ret = "".join(
        '<div class="chg" data-p="%s"%s><div class="hl"><span class="pill %s">%s %s</span> '
        '<b class="%s">%s</b></div><div class="muted small">%s</div></div>'
        % (c["key"], " hidden" if n else "", "up" if c["pct"] >= 0 else "down",
           "↑" if c["pct"] >= 0 else "↓", _pct(abs(c["pct"]), 2).lstrip("+"),
           "pos" if c["dollars"] >= 0 else "neg", _money(c["dollars"], True),
           " · ".join("%s %s" % (k, _pct(v)) for k, v in c["bench"].items()))
        for n, c in enumerate(changes)) or '<div class="hl muted">return starts after two runs</div>'
    today = next((r for r in history if r.get("date") == plan.get("generated_for")), {})
    dep = _cash_pill(today, *income_total(history))
    return ('<div class="card acct"><div class="top"><span class="muted">Account value</span>%s'
            '</div><div class="big">%s</div>'
            '%s%s<div class="alloc">%s</div><table class="legend">%s</table></div>'
            % (pick, _money(acct), ret, dep, bar, legend))


def _cash_pill(today: dict, inc: float, since: str) -> str:
    """One pill under the return (2026-11-12): today's deposit or withdrawal on the day it
    lands, otherwise the income total, with the rest in its tooltip."""
    flow, today_inc = (today or {}).get("flow") or 0, (today or {}).get("income") or 0
    tip = []
    if inc > 0:
        tip.append("income %s since %s" % (_money(inc), _short_day(since)))
    if today_inc:
        tip.append("%s%s income today" % ("+" if today_inc > 0 else "-", _money(abs(today_inc))))
    tip.append("dividends, interest and stock lending, from unexplained cash under $500; "
               "counted in the return")
    if flow:
        label, cls = ("+%s deposit today" % _dollars(flow), "up") if flow > 0 else \
            ("−%s withdrawn today" % _dollars(-flow), "warn")
    elif inc > 0:
        label, cls = "+%s income" % _money(inc), "dim"
    else:
        return ""
    return ('<div class="hl"><span class="pill %s" title="%s">%s</span></div>'
            % (cls, _e(" · ".join(tip)), _e(label)))


def tape(book: list) -> str:
    chips = []
    for b in sorted(book, key=lambda b: b["ticker"]):
        chg = b.get("change_pct")
        chips.append('<span class="chip"><b>%s</b> $%.2f%s</span>'
                     % (_e(b["ticker"]), b.get("price") or 0,
                        ' <span class="%s">%s</span>' % ("pos" if chg >= 0 else "neg",
                                                         _pct(chg)) if chg is not None else ""))
    if not chips:
        return ""
    # Two copies scrolled by half their width loop seamlessly; ~4s per chip keeps the pace
    # readable whatever the book's size. Hover pauses it; reduced-motion shows one still row.
    one = "".join(chips)
    return ('<div class="tape"><div class="tape-track" style="--tape-s:%ds"><div>%s</div>'
            '<div aria-hidden="true">%s</div></div></div>' % (max(20, 4 * len(chips)), one, one))


# The key under the Book (2026-11-11): the bar's symbols drawn as they appear, then the tips.
BOOK_KEY = (
    '<div class="key"><span title="the bar runs from half of fair value to fair value"><span '
    'class="track kbar"></span>to the exit, brightest within 5%</span>'
    '<span><span class="kdot"></span>price</span>'
    '<span><span class="ktick"></span>buy-below</span>'
    '<span><span class="kcost"></span>your average cost</span></div>')


def holdings_table(book: list, buys: list, tags: dict = None, news: dict = None,
                   free_cash: float = 0.0, slots: int = None, filed: set = frozenset(),
                   base: str = None) -> str:
    """The Book: holdings grouped by sector, biggest sector first, one line per name.

    One <tbody> per sector so the inline script can sort rows within each group. A
    sector's header carries its use of the cap and any industry it holds twice; the
    industry, insider tag and latest headline sit in the ticker's tooltip. Buys still
    working appear greyed in their sector.
    """
    import agent_value as av
    from agent_capture import SECTORS
    slots = slots or SLOT_COUNT
    tags, news = tags or {}, news or {}
    groups = {}
    for b in book:
        g = groups.setdefault(b.get("sector") or "Other", {"held": [], "pending": [], "value": 0.0})
        g["held"].append(b)
        g["value"] += (b.get("shares") or 0) * (b.get("price") or 0)
    new = [o for o in buys if not o["held"]]
    for o in new:
        g = groups.setdefault(o.get("sector") or "Other", {"held": [], "pending": [], "value": 0.0})
        g["pending"].append(o)
        g["value"] += o["shares"] * o["price"]
    adding = {o["ticker"]: o for o in buys if o["held"]}
    shared = {t for _, ts in shared_industries(book) for t in ts}

    bodies = []
    for sec in sorted(groups, key=lambda s: -groups[s]["value"]):
        g = groups[sec]
        inds = {}
        for b in g["held"]:
            k = b.get("industry_group") or b.get("industry")
            if k:
                inds[k] = inds.get(k, 0) + 1
        doubled = ["%s ×%d" % (k.lower() if k.startswith("Oil") else k, n)
                   for k, n in sorted(inds.items()) if n > 1]
        rows = ['<tr class="sec"><td colspan="5">%s · %d of %d%s</td></tr>'
                % (_e(sec), len(g["held"]) + len(g["pending"]), av.MAX_PER_SECTOR,
                   ' · <span class="warn">● %s</span>' % _e(", ".join(doubled))
                   if doubled else "")]
        for b in sorted(g["held"], key=lambda b: -(b.get("runway_pct") or -999)):
            t = b["ticker"]
            nw = news.get(t) or {}
            head = (nw.get("flagged") or [None])[0] or nw.get("latest")
            tip = [b.get("industry") or ""]
            if tags.get(t):
                tip.append(tags[t])
            if nw.get("flags"):
                tip.append("news: " + ", ".join(nw["flags"]))
            if head:
                tip.append("%s: %s" % (_short_day(head["when"]), head["headline"]))
            if t in adding:
                tip.append("+%g pending @ %.2f" % (adding[t]["shares"], adding[t]["price"]))
            BOOK_BADGES[t] = (watch_badges(b, filed, base)
                              + info_badges(t in shared, nw.get("flags"), tags.get(t),
                                            adding.get(t)))
            marks = _badges_html(BOOK_BADGES[t])
            if not b.get("in_snapshot", True):
                rows.append('<tr class="h" data-stock="%s"><td><b>%s*</b></td><td colspan="4" '
                            'class="muted">not in snapshot</td></tr>' % (_e(t), _e(t)))
                continue
            if b.get("fair") is None:
                pl = b.get("pnl_pct")
                rows.append('<tr class="h" data-stock="%s"><td><a class="tk" href="stock/%s.html">'
                            '<b>%s</b></a>%s</td>'
                            '<td class="muted">no fair value (no usable P/E)</td>'
                            '<td class="num">$%.2f</td><td class="num">%s</td><td></td></tr>'
                            % (_e(t), _e(t), _e(t), marks, b["price"],
                               _pct(pl) if pl is not None else ""))
                continue
            fair, bb, p = b["fair"], b["buy_below"], b["price"]
            lo = fair / 2.0
            pos = max(0.0, min(100.0, (p - lo) / (fair - lo) * 100)) if fair > lo else 0
            tick = (bb - lo) / (fair - lo) * 100 if fair > lo else 0
            # Average cost as a marker on the bar (2026-11-11): right of it is a gain.
            avg = b.get("avg_price")
            cost = ('<div class="cost" style="left:%.1f%%" title="your cost %.2f"></div>'
                    % (max(0.0, min(100.0, (avg - lo) / (fair - lo) * 100)), avg)
                    if avg and fair > lo else "")
            pl = b.get("pnl_pct")
            # Two lines a holding (2026-11-11): ticker, badges and figures, then the bar
            # across the whole row. The sort script moves a row and its bar line together.
            rows.append(
                '<tr class="h" data-stock="%s" data-price="%s" data-pl="%s" data-exit="%s">'
                '<td colspan="2" title="%s"><a class="tk" href="stock/%s.html"><b>%s</b></a>%s</td>'
                '<td class="num">$%.2f</td><td class="num"><span class="pill %s">%s</span></td>'
                '<td class="num">%s</td></tr>'
                '<tr class="hbar"><td colspan="5"><div class="track">'
                '<div class="tick" style="left:%.1f%%"></div>%s'
                '<div class="dot" style="left:calc(%.1f%% - 5px)" title="price %.2f"></div>'
                '</div></td></tr>'
                % (_e(t), p, pl if pl is not None else "", b["runway_pct"],
                   _e(" · ".join(x for x in tip if x)), _e(t), _e(t), marks, p,
                   "down" if (pl or 0) < 0 else "up",
                   ("↓ " if (pl or 0) < 0 else "↑ ") + _pct(abs(pl)).lstrip("+")
                   if pl is not None else "", _pct(b["runway_pct"], 0),
                   tick, cost, pos, p))
        for o in g["pending"]:
            rows.append('<tr class="pending"><td colspan="5"><span class="tk"><b>%s</b></span>'
                        '%s</td></tr>'
                        % (_e(o["ticker"]), _badges_html([(
                            "PENDING %g @ %.2f" % (o["shares"], o["price"]), "accent",
                            "new buy resting until it fills")])))
        bodies.append('<tbody class="group">%s</tbody>' % "".join(rows))
    open_slots = max(0, slots - len(book) - len(new))
    foot = ('<tbody><tr class="foot"><td colspan="5">%d open slot%s · %s cash free · %d of %d '
            'sectors unheld</td></tr></tbody>'
            % (open_slots, "" if open_slots == 1 else "s", _dollars(free_cash),
               len(SECTORS) - len([s for s in groups if s != "Other"]), len(SECTORS)))
    return ('<table class="book"><colgroup><col class="c-stock"><col class="c-bar">'
            '<col class="c-price"><col class="c-pl"><col class="c-exit"></colgroup>'
            '<thead><tr><th class="l" colspan="2" data-k="stock">Stock</th>'
            '<th data-k="price">Price</th><th data-k="pl">P&amp;L</th><th data-k="exit">'
            'To exit</th></tr></thead>%s%s</table>' % ("".join(bodies), foot))


# ---- watch badges and the coming-up list (2026-11-11) ------------------------------------
# Both read the watch fields the planner puts on each holding (deal_offer, thesis_watch,
# lower_count, report_wait, days_to_earnings, exit_price, estimate_change_pct). A plan from
# before those fields existed simply shows fewer of them.
ESTIMATE_NEAR_PCT = 7.0          # an estimate fall this large is shown as nearing the flag
NEAR_EXIT_PCT = 5.0              # a price this close under its exit is shown as nearing it
REPORT_AHEAD_DAYS = 7
REPORTED_BACK_DAYS = 4          # a result just out stays in Coming up this long


def _report_when(dte, raw, base: str = None) -> str:
    """'today after close', 'Thu Nov 12 before open', counted from `base` (the plan's day)."""
    tail = str(raw or "").rsplit("/", 1)[-1].strip().lower() if "/" in str(raw or "") else ""
    part = {"a": " after close", "b": " before open"}.get(tail, "")
    if dte == 0:
        return "today" + part
    if dte == 1:
        return "tomorrow" + part
    try:
        day = ((datetime.date.fromisoformat(base) if base else datetime.date.today())
               + datetime.timedelta(days=dte))
        return day.strftime("%a %b %-d") + part
    except (TypeError, ValueError):
        return str(raw or "")


# Each holding's Book badges from the last Book drawn, so its stock page shows the same
# pills (news, insider, shared industry, pending top-up as well as the watch ones).
BOOK_BADGES = {}


def watch_badges(b: dict, filed: set = frozenset(), base: str = None) -> list:
    """[(label, pill class, title)] for one holding, most serious first."""
    import agent_value as av
    out = []
    if b.get("thesis_break"):
        out.append(("SELLING", "down", "thesis break confirmed: " + "/".join(b["thesis_break"])))
    elif b.get("thesis_watch"):
        out.append(("THESIS 1/2", "down", "failing today: %s; sells if it fails on the next "
                    "snapshot" % "/".join(b["thesis_watch"])))
    if b.get("deal_offer"):
        out.append(("DEAL $%.2f" % b["deal_offer"], "accent",
                    "cash deal in deals.json; exit %.1f%% under the offer"
                    % av.DEAL_DISCOUNT_PCT))
    elif b["ticker"] in filed:
        out.append(("SEC FILING", "accent", "deal filing on EDGAR and no deals.json entry"))
    if b.get("estimate_cut"):
        out.append(("EST CUT %s" % _pct(b.get("estimate_change_pct"), 0), "warn",
                    "forward EPS down 10%+ over ~30 days: no top-ups"))
    if b.get("lower_count"):
        out.append(("LOWERING %d/%d" % (b["lower_count"], b.get("lower_needed") or 3), "dim",
                    "fair value under the exit; it is lowered after %d snapshots in a row"
                    % (b.get("lower_needed") or 3)))
    if b.get("report_wait"):
        out.append(("WAITS: REPORT", "dim", "top-up waits until Finviz posts the new quarter"))
    dte = b.get("days_to_earnings")
    if dte is not None and 0 <= dte <= REPORT_AHEAD_DAYS:
        label = ("TODAY" if dte == 0 else "TMRW" if dte == 1
                 else _report_when(dte, None, base)[:3].upper())
        out.append(("REPORTS " + label, "dim",
                    "reports " + _report_when(dte, b.get("earnings_date"), base)))
    return out


def info_badges(shared: bool, news_flags, insider: str, adding: dict = None) -> list:
    """The Book's report-only marks as worded badges (2026-11-11; were ●, ! and i)."""
    out = []
    if news_flags:
        more = " +%d" % (len(news_flags) - 1) if len(news_flags) > 1 else ""
        out.append(("NEWS: %s%s" % (news_flags[0].upper(), more), "down",
                    "headline flags (report-only): " + ", ".join(news_flags)))
    if insider:
        out.append(("INSIDER SELL" if "selling" in insider else "INSIDER BUY",
                    "down" if "selling" in insider else "up", insider + " (report-only)"))
    if shared:
        out.append(("SHARED INDUSTRY", "warn", "shares an industry with another holding"))
    if adding:
        out.append(("+%g PENDING" % adding["shares"], "dim",
                    "top-up of %g resting @ %.2f" % (adding["shares"], adding["price"])))
    return out


def _badges_html(badges: list) -> str:
    if not badges:
        return ""
    return '<span class="badges">%s</span>' % "".join(
        '<span class="pill %s" title="%s">%s</span>' % (c, _e(t), _e(lbl))
        for lbl, c, t in badges)


_WAITS_NEW = re.compile(r"^(\w+): would qualify as a new position, but waits")


def stale_deals(plan: dict) -> list:
    """[(ticker, why)] for deals.json entries to remove; never raises."""
    try:
        import agent_filings as af
        return af.stale_deals(af.load_deals(), plan,
                              plan.get("generated_for") or datetime.date.today().isoformat())
    except Exception:                       # noqa: BLE001
        return []


def earnings_lines(plan: dict, rows: list) -> list:
    """[(days, html)] from Robinhood's calendar (agent_earnings), report-only: reports just
    out, and upcoming ones whose date the Finviz line does not already give."""
    base, out = plan.get("generated_for"), []
    for r in rows or []:
        dte, t = r["days_to_report"], _e(r["ticker"])
        act, est = r.get("eps_actual"), r.get("eps_estimate")
        if act is not None:
            if -REPORTED_BACK_DAYS <= dte <= 0:
                out.append((dte, "<b>%s</b> reported %s: EPS %.2f%s (Robinhood)" % (
                    t, _e(_report_when(dte, None, base)), act,
                    " vs %.2f expected" % est if est is not None else "")))
        elif 0 <= dte <= REPORT_AHEAD_DAYS and r.get("finviz_date") != r["date"]:
            part = {"am": "/b", "pm": "/a"}.get(r.get("timing"))
            out.append((dte, "<b>%s</b> reports %s per Robinhood%s; Finviz has %s" % (
                t, _e(_report_when(dte, part, base)),
                "" if r.get("confirmed") else " (tentative)",
                _e(r.get("finviz_date") or "no date"))))
    return out


def coming_up(plan: dict, alerts: list = None, stale: list = None, flags: dict = None,
              earnings: list = None) -> list:
    """[(class, html)] -- what the next few runs may act on, most pressing first."""
    first, reports, rest = [], [], []
    base = plan.get("generated_for")
    for t, why in stale or []:
        first.append(("urgent", "<b>%s</b> deals.json entry is stale (%s): remove it, or "
                      "update the offer and expiry" % (_e(t), _e(why))))
    for t in sorted(flags or {}):
        fs = flags[t]
        first.append(("urgent", "<b>%s</b> red-flag SEC filing (%s): report-only, worth a look"
                      % (_e(t), _e("; ".join("%s %s, %s" % (
                          "8-K item " + ", ".join(f["items"]) if f.get("items") else f["form"],
                          f["date"], f["flag"]) for f in fs[:2])))))
    for t, fs in alerts or []:
        first.append(("urgent", "<b>%s</b> SEC deal filing (%s): add the offer to deals.json "
                      "if it is a cash deal for %s"
                      % (_e(t), _e(", ".join("%s %s" % (f["form"], f["date"])
                                             for f in fs[:2])), _e(t))))
    for b in plan.get("positions") or []:
        t = _e(b["ticker"])
        if b.get("thesis_break"):
            first.append(("urgent", "<b>%s</b> thesis break confirmed (%s): day sell placed"
                          % (t, _e("/".join(b["thesis_break"])))))
        elif b.get("thesis_watch"):
            first.append(("urgent", "<b>%s</b> failing %s today; sells if it fails on the next "
                          "snapshot" % (t, _e("/".join(b["thesis_watch"])))))
        if b.get("deal_offer"):
            rest.append(("", "<b>%s</b> under a $%.2f cash deal; exit just under the offer"
                         % (t, b["deal_offer"])))
        dte = b.get("days_to_earnings")
        if dte is not None and 0 <= dte <= REPORT_AHEAD_DAYS:
            reports.append((dte, "<b>%s</b> reports %s" % (t, _e(_report_when(
                dte, b.get("earnings_date"), base)))))
        if b.get("report_wait"):
            rest.append(("", "<b>%s</b> top-up waits for Finviz to post its report" % t))
        if b.get("lower_count"):
            rest.append(("", "<b>%s</b> exit lowering: %d of %d snapshots under, %.1f%% gap"
                         % (t, b["lower_count"], b.get("lower_needed") or 3,
                            (1 - b["fair"] / b["exit_price"]) * 100
                            if b.get("fair") and b.get("exit_price") else 0.0)))
        ex, p = b.get("exit_price"), b.get("price")
        if ex and p and not b.get("deal_offer") and 0 <= (ex - p) / ex * 100 <= NEAR_EXIT_PCT:
            rest.append(("", "<b>%s</b> $%.2f is %.1f%% under its $%.2f exit"
                         % (t, p, (ex - p) / ex * 100, ex)))
        chg = b.get("estimate_change_pct")
        if chg is not None and not b.get("estimate_cut") and chg <= -ESTIMATE_NEAR_PCT:
            rest.append(("", "<b>%s</b> estimates %s in ~30 days; no top-ups from −10%%"
                         % (t, _pct(chg))))
    for o in plan.get("open_buys") or []:
        dte = o.get("days_to_earnings")
        if not o.get("held") and dte is not None and 0 <= dte <= REPORT_AHEAD_DAYS:
            reports.append((dte, "<b>%s</b> (buy pending) reports %s"
                            % (_e(o["ticker"]), _e(_report_when(dte, o.get("earnings_date"),
                                                                 base)))))
    reports += earnings_lines(plan, earnings)
    for n in plan.get("notes") or []:
        m = _WAITS_NEW.match(n)
        if m:
            rest.append(("", "<b>%s</b> would be bought, waits for Finviz to post its report"
                         % _e(m.group(1))))
    return first + [("", h) for _, h in sorted(reports, key=lambda r: r[0])] + rest


def coming_up_card(items: list) -> str:
    if not items:
        return ""
    return ('<div class="card"><h3>Coming up<span>next few runs</span></h3><ul class="watch">%s'
            '</ul></div>' % "".join('<li%s>%s</li>' % (' class="urgent"' if c else "", h)
                                     for c, h in items))


def income_total(history: list):
    """(total, first date) of income recorded in the history, or (0.0, None)."""
    rows = [r for r in history if "income" in r]
    return (round(sum(r.get("income") or 0.0 for r in rows), 2),
            rows[0]["date"] if rows else None)


def analyst_card(note: dict) -> str:
    """Headline and watch list; the whole note is the sidebar's Analyst page."""
    if not note:
        return ""
    watch = "".join("<li><b>%s</b> %s</li>" % (_e(w["ticker"]), _e(w["why"]))
                    for w in note.get("watch") or [])
    return ('<div class="card analyst"><h3>✦ Analyst%s<span>advisory</span></h3>'
            '<p class="lead">%s</p>%s</div>'
            % (" · weekly review" if note.get("kind") == "weekly" else "",
               _e(note.get("headline", "")),
               ('<ul class="watch">%s</ul>' % watch) if watch else ""))


def _orders_of(payload) -> list:
    d = (payload or {}).get("data") or {}
    return (d.get("orders") or []) if isinstance(d, dict) else (d if isinstance(d, list) else [])


def order_status(item: dict, live: bool, refused: bool, results: dict = None,
                 post_orders: dict = None, post_fills: dict = None) -> tuple:
    """(css, text) for one plan item: what the broker last said about it.

    The executor's results say whether each order was confirmed when sent; the refetch right
    after it (orders_<date>-post, fills_<date>-post) says whether any of it has filled since.
    Orders go in after the close, so most read "working" until the next session.
    """
    if refused:
        return "dim", "not sent · plan refused"
    if not live:
        return "dim", "not sent · dry run"
    if results is None:
        return "dim", "sent · no result file"
    ref = item.get("ref_id") or item.get("order_id")
    if any(u.get("ref") == ref or (u.get("ticker"), u.get("action"))
           == (item["ticker"], item["action"]) for u in results.get("unverified") or []):
        return "warn", "sent · not confirmed"
    if any((n.get("ref_id") or n.get("order_id")) == ref for n in results.get("not_sent") or []):
        return "dim", "not sent · run stopped"
    if item["action"] == "cancel":
        return "dim", "cancelled"
    import agent_execute

    def mine(o):        # by ref, or by what it is (the broker rewrites refs since 10-14)
        return o.get("ref_id") == ref or agent_execute.same_order(item, o)
    filled = next((o for o in _orders_of(post_fills) if mine(o)), None)
    if filled:
        avg = filled.get("average_price") or filled.get("price")
        return "up", "filled" + (" @ $%.2f" % float(avg) if avg else "")
    working = next((o for o in _orders_of(post_orders) if mine(o)), None)
    done = float((working or {}).get("cumulative_quantity") or 0)
    if done:
        return "up", "partly filled · %g of %g" % (done, float(item["shares"]))
    return "up", "placed · working"


_BELOW = re.compile(r"([\d.]+)% below the ([\d.]+) buy-below")


def order_why(item: dict, plan: dict) -> str:
    """The plan's rule, said for a reader: why this order, and what it is waiting for."""
    rule = item.get("rule") or ""
    pos = {b["ticker"]: b for b in plan.get("positions") or []}.get(item["ticker"]) or {}
    last = pos.get("price")
    if item["action"] == "cancel":
        return "Cancel the open order · " + rule
    if item["action"] == "place_sell":
        whole = pos and abs(float(pos.get("shares") or 0) - float(item["shares"])) < 1e-9
        kind = ("Thesis-break exit, day order" if item.get("reason") == "thesis_break"
                else "Trim back to the slot, day order" if item.get("reason") == "trim"
                else "Exit resized to the shares left after the trim" if "after the trim" in rule
                else "Exit resized to the whole position" if rule.startswith("resize")
                else "Exit repriced up to fair value" if rule.startswith("reprice")
                else "Fair-value exit")
        out = kind + (", whole position" if whole and "whole" not in kind else "")
        gates = re.search(r"\(([^)]*)\)", rule) if item.get("reason") == "thesis_break" else None
        if gates:
            out += " · failed " + gates.group(1)
        if last:
            gap = (item["limit_price"] - last) / last * 100.0
            out += " · last $%.2f, %s" % (last, "needs +%.1f%%" % gap if gap > 0
                                          else "%.1f%% under the last price" % -gap)
        return out
    m = _BELOW.search(rule)
    under = " · %s%% under buy-below $%s" % (m.group(1), m.group(2)) if m else ""
    if item.get("new_position"):
        rank = re.search(r"rank (\d+)", rule)
        if not (rank or m):
            return rule
        return "New position%s%s%s" % (" · rank " + rank.group(1) if rank else "",
                                       " · " + item["sector"] if item.get("sector") else "",
                                       under)
    return "Top-up at the close" + under


_TIF = {"gtc": "good till cancelled", "gfd": "good for the day"}


def order_rows(plan: dict, live: bool, run_files: dict = None) -> list:
    """Every item, spelled out: [{kind, label, shares, ticker, price, tif, total, why,
    status, status_css}]."""
    rf = run_files or {}
    refused = bool(plan.get("refusals"))
    out = []
    for it in plan.get("items") or []:
        css, st = order_status(it, live, refused, rf.get("results"), rf.get("orders_post"),
                               rf.get("fills_post"))
        sell = it["action"] == "place_sell"
        out.append({
            "kind": "cancel" if it["action"] == "cancel" else "sell" if sell else "buy",
            "label": ("Cancel" if it["action"] == "cancel"
                      else "Limit sell" if sell else "Limit buy"),
            "ticker": it["ticker"], "shares": it.get("shares"),
            "price": it.get("limit_price"),
            "tif": _TIF.get(it.get("time_in_force"), it.get("time_in_force") or ""),
            "total": (it.get("shares") or 0) * (it.get("limit_price") or 0),
            "why": order_why(it, plan), "status": st, "status_css": css,
            "placed": live and not refused and css != "dim",
        })
    return out


def _dollars2(v) -> str:
    return "$%s" % format(v, ",.2f")


def _run_when(plan: dict, runs: list) -> str:
    """' · Tue 17:31 ET' for the plan's run, or ' · Tue Nov 10' when the log has no time."""
    day = plan.get("generated_for") or ""
    try:
        wd = datetime.date.fromisoformat(day).strftime("%a")
    except ValueError:
        return ""
    run = next((r for r in runs or [] if r["date"] == day), None)
    if run and run.get("start_et"):
        return " · %s %s ET" % (wd, _e(run["start_et"]))
    return " · %s" % _e(_long_date(day)[:10])


def _status_line(runs: list, next_run: str, live: bool) -> str:
    last = runs[0] if runs else None
    out = ""
    if last:
        out += '<span><span class="%s">%s</span> ran %s ET</span>' % (
            {"ok": "pos", "failed": "neg", "refused": "warn", "running": "warn"}[last["outcome"]],
            {"ok": "✓", "failed": "✗", "refused": "!", "running": "…"}[last["outcome"]],
            _e(last.get("start_et") or last["start"][:5]))
    if next_run:
        out += "<span>%s</span>" % _e(next_run.replace("Next: ", "next "))
    # The mode pill turns red when the last run failed. The page script also reads auth.json
    # (written by the morning sign-in check) and turns it red when Claude is signed out or
    # Robinhood is unreachable, without waiting for the next run to redraw the page.
    if last and last["outcome"] == "failed":
        out += ('<span class="pill down" id="modepill" title="%s">RUN FAILED</span>'
                % _e(last["detail"]))
    else:
        out += '<span class="pill %s" id="modepill">%s</span>' % (
            "live" if live else "dry", "LIVE" if live else "DRY RUN")
    return out


def render(plan: dict, history: list, runs: list, *, next_run: str = "",
           live: bool = False, failed: bool = False, now: str = "",
           trades: list = None, tags: dict = None, news: dict = None,
           analyst: dict = None, alerts: list = None, flags: dict = None,
           earnings: list = None) -> str:
    import agent_trades
    import web_theme
    book = plan.get("positions") or []
    h = history_row(plan)
    buys = working_buys(plan, live)
    committed = sum(o["shares"] * o["price"] for o in buys)
    free = max(0.0, (plan.get("cash") or 0) - committed)
    ts = agent_trades.summary(trades or [])
    acct = plan.get("account_value") or 0
    invested = h["equity"] / acct * 100 if acct else 0.0
    items = plan.get("items") or []
    n_new = sum(1 for o in buys if not o["held"])

    refused = "".join('<div class="call"><b>Refused.</b> %s</div>' % _e(r)
                      for r in plan.get("refusals") or [])
    unreal = ('%s · <span class="%s">%s unrealized</span>'
              % (_dollars(h["equity"]), "neg" if h["unrealized"] < 0 else "pos",
                 _money(h["unrealized"], True))) if book else ""

    def tile(label, value, sub, cls="", href=None):
        # One cell of the summary strip under the ticker tape (2026-11-11; it was four
        # cards under the analyst note).
        inner = ('<div class="muted small">%s</div><div class="sv %s">%s</div>'
                 '<div class="muted small">%s</div>' % (label, cls, value, sub))
        return ('<a class="cell" href="%s">%s</a>' % (href, inner) if href
                else '<div class="cell">%s</div>' % inner)

    tiles = "".join((
        tile("Last run", _e(run_count(plan, failed)), _e(run_mix(items, live))
             + _run_when(plan, runs), href="runs.html"),
        tile("Slots", "%d / %d" % (len(book), SLOT_COUNT),
             ("+%d pending · " % n_new if n_new else "") + "%.0f%% invested" % invested),
        tile("Free cash", _dollars(free), "%s held for buys" % _dollars(committed)
             if committed else "nothing reserved"),
        tile("Realized", _money(ts["pnl"], True) if ts else "—",
             "%d trades · %d won" % (ts["count"], ts["wins"]) if ts else "no closed trades",
             ("pos" if ts.get("pnl", 0) >= 0 else "neg") if ts else "", "trades.html"),
    ))
    body = (refused + tape(book) + '<div class="card strip">%s</div>' % tiles
            + '<div class="grid-top">%s%s</div>' % (account_card(plan, history, book, committed),
                                                   chart_card(history))
            + '<div class="grid-main"><div class="card"><h3>Book<span>%s</span></h3>%s'
              '%s</div>'
              '<div class="stack">%s%s</div>'
              '</div>' % (unreal, holdings_table(book, buys, tags, news, free,
                                                 filed={t for t, _ in alerts or []},
                                                 base=plan.get("generated_for")),
                          BOOK_KEY,
                          coming_up_card(coming_up(plan, alerts, stale_deals(plan), flags, earnings)),
                          analyst_card(analyst) + movers_card(plan))
            + '<footer>Generated %s · refreshes every 5 minutes</footer>' % _e(now))
    return web_theme.page("RH Agent", "dashboard", body,
                          crumb="Dashboard", context=_long_date(plan.get("generated_for")),
                          status=_status_line(runs, next_run, live))


TRADES_STYLE = """<style>
.tstrip{grid-template-columns:repeat(5,minmax(0,1fr))}
.ttwo{display:grid;grid-template-columns:2fr 1fr;gap:12px;align-items:stretch;margin-bottom:12px}
.ttwo .card{margin:0}
.curve{width:100%;font-size:10px;fill:var(--dim)}
.rsn{display:grid;grid-template-columns:1fr auto auto;gap:6px 14px;font-size:12.5px;align-items:center}
.rsn .bar{grid-column:1/-1;height:6px;border-radius:3px;background:var(--soft);position:relative;margin:-2px 0 6px}
.rsn .bar i{position:absolute;top:0;height:6px;border-radius:3px}
.rsn .bar i.z{left:50%;width:1px;height:10px;top:-2px;background:var(--dim)}
table.tl td{vertical-align:middle;white-space:nowrap}
.rb{position:relative;height:8px;background:var(--soft);border-radius:4px;min-width:110px}
.rb .z{position:absolute;left:50%;top:-3px;width:1px;height:14px;background:var(--dim)}
.rb .f{position:absolute;top:0;height:8px;border-radius:4px}
.rb .f.pos{background:var(--up)}.rb .f.neg{background:var(--down)}
@media (max-width:980px){.ttwo{grid-template-columns:minmax(0,1fr)}}
@media (max-width:640px){.tstrip{grid-template-columns:repeat(2,minmax(0,1fr))}
.tstrip .cell:nth-child(odd){border-left:0}}
</style>"""
TRADE_REASONS = {"fair-value exit": ("fair-value exit", "up"), "thesis break": ("thesis break", "down"),
                 "sold by hand": ("sold by hand", "warn"),
                 "manual, before the valuation rules": ("before the rules", "dim")}


def _reason_pill(r: str) -> str:
    label, css = TRADE_REASONS.get(r, (r, "dim"))
    return '<span class="pill %s" title="%s">%s</span>' % (css, _e(r), _e(label))


def _pnl_curve(trades: list, since: str, today: str, w: int = 760, h: int = 170) -> str:
    """Cumulative realized P&L as a step line from `since` to `today`, a dot per sale."""
    pts, run = [], 0.0
    for t in sorted(trades, key=lambda t: (t["closed"], t["ticker"])):
        run += t["pnl"]
        pts.append((t["closed"], run, t))
    d0 = datetime.date.fromisoformat(since)
    d1 = max(datetime.date.fromisoformat(today), datetime.date.fromisoformat(pts[-1][0]),
             d0 + datetime.timedelta(days=1))
    x = lambda d: 46 + (w - 56) * (datetime.date.fromisoformat(d) - d0).days / (d1 - d0).days
    vals = [0.0] + [p[1] for p in pts]
    step = max(50, int(round((max(vals) - min(vals)) / 3 / 50.0)) * 50 or 50)
    lo = (int(min(vals) // step)) * step
    hi = (int(max(vals) // step) + 1) * step
    y = lambda v: 10 + (h - 30) * (hi - v) / float(hi - lo)
    grid = "".join('<line x1="46" x2="%d" y1="%.1f" y2="%.1f" stroke="var(--line)"/>'
                   '<text x="40" y="%.1f" text-anchor="end">%s</text>'
                   % (w - 10, y(v), y(v), y(v) + 3, ("−$%d" % -v) if v < 0 else "$%d" % v)
                   for v in range(lo, hi + 1, step))
    path = "M%.1f %.1f" % (x(since), y(0))
    for d, v, _ in pts:
        path += " H%.1f V%.1f" % (x(d), y(v))
    path += " H%.1f" % x(d1.isoformat())
    dots = "".join('<circle cx="%.1f" cy="%.1f" r="3.2" fill="var(--%s)"><title>%s %s · %s · %s'
                   '</title></circle>' % (x(d), y(v), "up" if t["pnl"] >= 0 else "down", d,
                                          _e(t["ticker"]), _money(t["pnl"], True), _e(t["reason"]))
                   for d, v, t in pts)
    months, m = [], datetime.date(d0.year, d0.month, 1)
    while m <= d1:
        if m >= d0:
            months.append('<text x="%.1f" y="%d" text-anchor="middle">%s</text>'
                          % (x(m.isoformat()), h - 4, m.strftime("%b")))
        m = datetime.date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return ('<svg viewBox="0 0 %d %d" class="curve">%s<path d="%s" fill="none" '
            'stroke="var(--accent)" stroke-width="2"/>%s%s</svg>'
            % (w, h, grid, path, dots, "".join(months)))


def trades_page(trades: list, live: bool = False, today: str = None) -> str:
    import agent_trades
    import web_theme
    s = agent_trades.summary(trades)
    since = agent_trades.VALUE_SINCE
    today = today or datetime.date.today().isoformat()

    def rbar(v, span=50.0):
        w = min(abs(v), span) / span * 50
        side = ("left:%.1f%%;width:%.1f%%" % (50 - w, w) if v < 0 else
                "left:50%%;width:%.1f%%" % w)
        return ('<div class="rb"><div class="z"></div><div class="f %s" style="%s"></div></div>'
                % ("neg" if v < 0 else "pos", side))

    rows = "".join(
        '<tr><td><b>%s</b></td><td>%s</td><td class="muted hide-sm">%s → %s · %dd</td>'
        '<td class="num hide-sm">%g</td><td class="num hide-sm">$%.2f → $%.2f</td>'
        '<td class="num %s">%s</td><td class="num %s">%s</td><td class="hide-sm" '
        'style="width:150px">%s</td></tr>'
        % (_e(t["ticker"]), _reason_pill(t["reason"]), _e(t["opened"]), _e(t["closed"]),
           t["days"], t["shares"], t["entry"], t["exit"], "neg" if t["pnl"] < 0 else "pos",
           _money(t["pnl"], True), "neg" if t["return_pct"] < 0 else "pos",
           _pct(t["return_pct"]), rbar(t["return_pct"]))
        for t in sorted(trades, key=lambda t: (t["closed"], t["ticker"]), reverse=True))
    if s:
        won = sum(t["pnl"] for t in trades if t["pnl"] > 0)
        lost = -sum(t["pnl"] for t in trades if t["pnl"] < 0)
        best = max(trades, key=lambda t: t["pnl"])
        worst = min(trades, key=lambda t: t["pnl"])
        cells = (("Realized", _money(s["pnl"], True), "pos" if s["pnl"] >= 0 else "neg",
                  "since %s" % since),
                 ("Won", "%d of %d" % (s["wins"], s["count"]), "",
                  "%d%% hit rate" % round(s["wins"] * 100.0 / s["count"])),
                 ("Win $ / loss $", "%.1f×" % (won / lost) if lost else "—", "",
                  "%s won · %s lost" % (_money(won), _money(lost))),
                 ("Average trade", _pct(s["avg_return_pct"]),
                  "pos" if s["avg_return_pct"] >= 0 else "neg", "held %.0f days" % s["avg_days"]),
                 ("Best / worst", "%s / %s" % (best["ticker"], worst["ticker"]), "",
                  "%s · %s" % (_money(best["pnl"], True), _money(worst["pnl"], True))))
    else:
        cells = (("Realized", "—", "", "since %s" % since), ("Won", "—", "", ""),
                 ("Win $ / loss $", "—", "", ""), ("Average trade", "—", "", ""),
                 ("Best / worst", "—", "", ""))
    strip = '<div class="card strip tstrip">%s</div>' % "".join(
        '<div class="cell"><div class="muted small">%s</div><div class="sv %s">%s</div>'
        '<div class="muted small">%s</div></div>' % (k, c, _e(v), _e(sub)) for k, v, c, sub in cells)
    top = ""
    if s:
        per = {}
        for t in trades:
            r = per.setdefault(t["reason"], [0, 0, 0.0])
            r[0] += 1
            r[1] += t["pnl"] > 0
            r[2] += t["pnl"]
        mx = max(abs(v[2]) for v in per.values()) or 1.0
        reasons = []
        for r, (n, w, p) in sorted(per.items(), key=lambda kv: -kv[1][2]):
            wd = abs(p) / mx * 50
            side = ("left:50%%;width:%.1f%%" % wd if p >= 0 else
                    "left:%.1f%%;width:%.1f%%" % (50 - wd, wd))
            reasons.append('<div>%s</div><div class="muted small">%d trade%s · %d won</div>'
                           '<div class="num %s">%s</div><div class="bar"><i class="z"></i>'
                           '<i style="%s;background:var(--%s)"></i></div>'
                           % (_reason_pill(r), n, "" if n == 1 else "s", w,
                              "pos" if p >= 0 else "neg", _money(p, True), side,
                              "up" if p >= 0 else "down"))
        top = ('<div class="ttwo"><div class="card"><h3>Realized P&amp;L over time<span>each dot '
               'is a sale · hover for details</span></h3>%s</div><div class="card"><h3>By reason'
               '</h3><div class="rsn">%s</div></div></div>'
               % (_pnl_curve(trades, since, today), "".join(reasons)))
    body = TRADES_STYLE + strip + top + (
        '<div class="card"><h3>Closed trades<span>value book since %s · newest first</span></h3>'
        '<div style="overflow-x:auto"><table class="list tl"><tr><th>Stock</th><th>Why it sold'
        '</th><th class="hide-sm">Held</th><th class="num hide-sm">Shares</th><th class="num '
        'hide-sm">Entry → exit</th><th class="num">P&amp;L</th><th class="num">Return</th>'
        '<th class="hide-sm"></th></tr>%s</table></div></div>'
        % (since, rows or '<tr><td colspan="8" class="muted">No closed trades yet.</td></tr>'))
    return web_theme.page("RH Agent · trades", "trades", body, crumb="Trades",
                          context="since %s" % _short_day(since), status=_page_status(live))


RANK_STATES = (("held", "up", "held"), ("buying", "accent", "buy working"),
               ("next", "accent", "next up"), ("blocked", "warn", None),
               ("price", "dim", "waiting on price"))


def _blocked_label(c: dict) -> str:
    by = ", ".join(c.get("blocked_by") or [])
    if c["status"] == "sector full":
        return "sector full · %s" % by
    if c["status"] == "industry held":
        return "industry held · %s" % by
    if c["status"] == "rebuy cooldown":
        return "cooldown · %s" % by if by else "cooldown"
    return c["status"].replace("fails gate: ", "gate: ")


def _move(c: dict) -> str:
    was = c.get("prior_rank")
    if was is None:
        return '<span class="mv muted">new</span>'
    d = was - c["rank"]
    if not d:
        return ""
    return '<span class="mv %s">%s%d</span>' % ("pos" if d > 0 else "neg",
                                                 "↑" if d > 0 else "↓", abs(d))


RANK_STYLE = """<style>
.rgrid{display:grid;grid-template-columns:repeat(20,minmax(0,1fr));gap:3px}
.rgrid .pt{font:600 11px ui-monospace,"SF Mono",Menlo,monospace;padding:5px 0 4px;text-align:center;
 border-radius:4px;border:1px solid transparent;cursor:default;transition:opacity .15s;line-height:1.15;
 overflow:hidden}
.rgrid .pt small{display:block;font-weight:400;font-size:9.5px;opacity:.8}
.rgrid .held,.rgrid .buying{background:var(--up-bg);color:var(--up)}
.rgrid .blocked{background:var(--warn-bg);color:var(--warn)}
.rgrid .price{background:var(--card2);color:var(--dim)}
.rgrid .price.near{color:var(--ink);border-color:var(--mid)}
.rgrid .next{background:var(--accent-bg);color:var(--accent)}
.rkey{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:11.5px;color:var(--mid);margin-top:10px}
.rkey i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.cardh{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:10px;flex-wrap:wrap}
.cardh h3{margin:0}.fbtns{display:flex;gap:6px;flex-wrap:wrap}.fchip .cnt{margin-left:4px;opacity:.6;font-size:11px}
.rtwo{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:start;margin:12px 0}
.rtwo .card{margin:0}
table.rk td,table.rs td{vertical-align:middle;white-space:nowrap}
table.rs td:nth-child(1){width:64px}table.rs td:nth-child(2){width:64px}table.rs td:nth-child(4){width:110px}
table.rk th.r,table.rk td.r,table.rk th.num{text-align:right}
.gb{position:relative;height:6px;background:var(--soft);border-radius:3px;min-width:90px}
.gb .mid{position:absolute;left:50%;top:-3px;width:1px;height:12px;background:var(--dim)}
.gb .fill{position:absolute;top:0;height:6px;border-radius:3px}.gb .under{background:var(--up)}
.gb .over{background:var(--mid);opacity:.5}
@media (max-width:980px){.rtwo{grid-template-columns:minmax(0,1fr)}}
@media (max-width:640px){.rgrid{grid-template-columns:repeat(10,minmax(0,1fr))}}
</style>"""


def _rank_gap(c: dict):
    """(gap vs buy-below as % of buy-below, needs-% as a share of price) or (None, None)."""
    bb, px = c.get("buy_below"), c.get("price")
    if not (bb and px):
        return None, None
    return (px - bb) / bb * 100.0, max(0.0, (px - bb) / px * 100.0)


def _rank_short(c: dict) -> tuple:
    """(pill css, short label, full label) for the Status column."""
    st = c.get("state", "blocked")
    css = {k: (cl, l) for k, cl, l in RANK_STATES}
    pill_css, label = css.get(st, ("warn", None))
    full = label or _blocked_label(c)
    if st == "price":
        return pill_css, "waiting", full
    if st != "blocked":
        return pill_css, full, full
    by = ", ".join(c.get("blocked_by") or [])
    if c.get("status") == "sector full":
        return pill_css, "%s full" % (c.get("sector") or "sector"), full
    if c.get("status") == "industry held":
        return pill_css, "industry: %s" % by if by else "industry held", full
    return pill_css, full, full


def rank_page(asof: str, cands: list, live: bool = False) -> str:
    """The screen's top 100 as a rank grid, two short lists and the full table; one row of
    filter buttons drives all of them."""
    import web_theme
    count = {k: sum(1 for c in cands if c.get("state") == k) for k, _, _ in RANK_STATES}
    for c in cands:
        c["_gap"], c["_need"] = _rank_gap(c)

    def gap_html(c):
        g, need = c["_gap"], c["_need"]
        if g is None:
            return '<span class="muted">—</span>'
        return ('<span class="pos nw">%.1f%% under</span>' % -g if g <= 0 else
                '<span class="muted nw">needs −%.1f%%</span>' % need)

    def gap_bar(c, span=30.0):
        g = c["_gap"]
        if g is None:
            return ""
        w = min(abs(g), span) / span * 50
        side = ("left:%.1f%%;width:%.1f%%" % (50 - w, w) if g <= 0 else
                "left:50%%;width:%.1f%%" % w)
        return ('<div class="gb"><div class="mid"></div><div class="fill %s" style="%s"></div>'
                '</div>' % ("under" if g <= 0 else "over", side))

    def pill(c):
        css, short, full = _rank_short(c)
        return '<span class="pill %s" title="%s">%s</span>' % (css, _e(full), _e(short))

    near = lambda c: c.get("state") == "price" and c["_need"] is not None and c["_need"] <= 5
    # the grid: every name as a tile in rank order
    tiles = []
    for c in cands:
        g = c["_gap"]
        sub = "" if g is None else ("%.0f%%↓" % -g if g <= 0 else "−%.0f%%" % c["_need"])
        tiles.append('<div class="pt %s%s" data-s="%s" title="#%d %s · %s · %s · %s">%s'
                     '<small>%s</small></div>'
                     % (c.get("state", "blocked"), " near" if near(c) else "", c.get("state", "blocked"),
                        c["rank"], _e(c["ticker"]), _e(c.get("industry_group") or ""),
                        _e(_rank_short(c)[2]), re.sub("<[^>]+>", "", gap_html(c)),
                        _e(c["ticker"]), sub))
    filters = (("all", "All %d" % len(cands), len(cands)), ("held", "Held", count["held"]),
               ("buying", "Buying", count["buying"]), ("next", "Next up", count["next"]),
               ("blocked", "Blocked", count["blocked"]),
               ("price", "Waiting on price", count["price"]))
    btns = "".join('<button class="fchip%s" data-f="%s">%s<span class="cnt">%d</span></button>'
                   % (" on" if f == "all" else "", f, l, n) for f, l, n in filters)
    key = ('<div class="rkey"><span><i style="background:var(--up)"></i>held / buying</span>'
           '<span><i style="background:var(--warn)"></i>blocked</span>'
           '<span><i style="background:var(--accent)"></i>next up</span>'
           '<span><i style="background:var(--dim)"></i>waiting on price</span>'
           '<span><i style="border:1px solid var(--mid)"></i>within 5% of buy-below</span>'
           '<span>green % = under buy-below · grey −% = drop still needed</span></div>')
    grid = ('<div class="card"><div class="cardh"><h3>All %d by rank</h3><div class="fbtns">%s'
            '</div></div><div class="rgrid">%s</div>%s</div>'
            % (len(cands), btns, "".join(tiles) or '<span class="muted">No snapshot to rank.</span>',
               key))
    # the two short lists
    blocked = [c for c in cands if c.get("state") == "blocked"]
    price = [c for c in cands if c.get("state") == "price"]
    close = sorted([c for c in price if c["_gap"] is not None], key=lambda c: c["_gap"])[:10]
    cheap = sorted([c for c in blocked if c["_gap"] is not None and c["_gap"] <= 0],
                   key=lambda c: c["_gap"])[:10]

    def short_table(cs, why):
        return '<table class="list rs fl">%s</table>' % "".join(
            '<tr data-s="%s"><td class="num muted">%s%d</td><td><b>%s</b></td>'
            '<td class="muted">%s</td><td class="num">%s</td></tr>'
            % (c.get("state"), _move(c), c["rank"], _e(c["ticker"]), _e(why(c)), gap_html(c))
            for c in cs)

    shorts = []
    if close:
        shorts.append('<div class="card"><h3>Closest to buy-below<span>waiting on price</span></h3>'
                      '%s</div>' % short_table(close, lambda c: c.get("industry_group") or ""))
    if cheap:
        shorts.append('<div class="card"><h3>Cheap enough, but blocked<span>under buy-below'
                      '</span></h3>%s</div>' % short_table(cheap, lambda c: _rank_short(c)[1]))
    two = ('<div class="rtwo"%s>%s</div>' % (' style="grid-template-columns:1fr"'
                                            if len(shorts) == 1 else "", "".join(shorts))
           if shorts else '<div style="height:12px"></div>')
    # the full table
    rows = "".join(
        '<tr data-s="%s"><td class="num">%s%d</td><td><b>%s</b><div class="show-sm">%s</div></td>'
        '<td class="muted hide-sm">%s</td><td class="num">%s</td><td class="num hide-sm">%s</td>'
        '<td class="hide-sm" style="width:130px">%s</td><td class="num">%s</td>'
        '<td class="r hide-sm">%s</td></tr>'
        % (c.get("state", "blocked"), _move(c), c["rank"], _e(c["ticker"]), pill(c),
           _e(c.get("industry_group") or ""),
           "$%.2f" % c["price"] if c.get("price") else "—",
           "$%.2f" % c["buy_below"] if c.get("buy_below") else "—", gap_bar(c), gap_html(c),
           pill(c)) for c in cands)
    table = ('<div class="card"><h3>Top %d<span>snapshot %s · Magic Formula rank + sector trend · '
             '↑↓ vs the prior snapshot · new buys come only from this list</span></h3>'
             '<div style="overflow-x:auto"><table class="list rk fl"><tr><th class="num">Rank</th>'
             '<th>Stock</th><th class="hide-sm">Industry</th><th class="num">Price</th>'
             '<th class="num hide-sm">Buy-below</th><th class="hide-sm">vs buy-below</th>'
             '<th class="num">Gap</th><th class="r hide-sm">Status</th></tr>%s</table></div></div>'
             % (len(cands), _e(asof or "?"),
                rows or '<tr><td colspan="8" class="muted">No snapshot to rank.</td></tr>'))
    held_n, buy_n = count["held"], count["buying"]
    sector_n = sum(1 for c in blocked if c.get("status") == "sector full")
    ind_n = sum(1 for c in blocked if c.get("status") == "industry held")
    other_n = len(blocked) - sector_n - ind_n
    strip = '<div class="card strip">%s</div>' % "".join(
        '<div class="cell"><div class="muted small">%s</div><div class="sv">%d</div>'
        '<div class="muted small">%s</div></div>' % t for t in (
            ("Held / buying", held_n + buy_n, "%d held · %d buying" % (held_n, buy_n)),
            ("Next up", count["next"], "buyable; waiting for a slot, cash or order room"
             if count["next"] else "nothing buyable"),
            ("Blocked", len(blocked), "%d sector full · %d industry held%s"
             % (sector_n, ind_n, " · %d other" % other_n if other_n else "")),
            ("Waiting on price", len(price), "%d within 5%% of buy-below"
             % sum(1 for c in price if near(c)))))
    script = (
        '<script>(function(){var bs=document.querySelectorAll(".fchip");bs.forEach(function(b){'
        'b.onclick=function(){var f=b.dataset.f;bs.forEach(function(x){x.classList.toggle("on",'
        'x===b)});document.querySelectorAll(".rgrid .pt").forEach(function(p){p.style.opacity='
        '(f==="all"||p.dataset.s===f)?"":"0.15"});document.querySelectorAll("table.fl").forEach('
        'function(t){var n=0;t.querySelectorAll("tr[data-s]").forEach(function(r){var on=f==="all"'
        '||r.dataset.s===f;r.style.display=on?"":"none";if(on)n++});if(t.classList.contains("rs"))'
        't.closest(".card").style.display=n?"":"none"});var two=document.querySelector(".rtwo");'
        'if(two){var v=[].filter.call(two.children,function(c){return c.style.display!=="none"})'
        '.length;two.style.display=v?"":"none";two.style.gridTemplateColumns=v===1?"1fr":""}}})})()'
        '</script>')
    body = RANK_STYLE + strip + grid + two + table + script
    return web_theme.page("RH Agent · top 100", "rank", body, crumb="Top 100",
                          context="snapshot %s" % _short_day(asof) if asof else "",
                          status=_page_status(live))


RUNS_STYLE = """<style>
.rstrip{grid-template-columns:repeat(5,minmax(0,1fr))}
.rstack table.list th.num{text-align:right}
.rstack table.list td{vertical-align:middle}
.rstack table.ro td{vertical-align:top}
.otk{margin-top:4px;display:flex;gap:4px;align-items:center}
.rstack table.ro .oc{text-align:center}
.owhy{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:3;line-clamp:3;overflow:hidden}
.ofl{margin-top:4px;display:flex;gap:4px;height:20px;align-items:center}
.ofl .itag{font-size:11px;padding:2px 7px;border-radius:6px;background:var(--warn-bg);color:var(--warn)}
.rstack table.wl td:first-child,.rstack table.wl th:first-child{width:22%}
.rcols{display:grid;grid-template-columns:3fr 2fr;gap:12px;align-items:stretch}
.rstack>.card:last-child{flex:1}
#runmore{margin-top:10px}
table.ro tr:last-child .ofl:empty{display:none}
.rstack{display:flex;flex-direction:column;gap:12px;min-width:0}.rstack .card{margin:0}
table.ro td{vertical-align:top}table.ro td.nw{white-space:nowrap}
.osub{font-size:11.5px;color:var(--dim);margin-top:2px}
.dots{display:inline-flex;gap:3px;vertical-align:middle}
.dots i{width:8px;height:8px;border-radius:50%;background:var(--soft);border:1px solid var(--line)}
.dots i.on{background:var(--warn);border-color:var(--warn)}
.rcols .rstack>.card.hbc:last-child{flex:0 0 auto}
.hbt{width:100%;border-collapse:collapse;font-size:12px}
.hbt td{padding:5px 0;border-top:1px solid var(--line);vertical-align:top}.hbt tr:first-child td{border-top:0}
.hbt td:first-child{padding-right:12px;white-space:nowrap;width:1%}.hbt b[title]{cursor:help}
.hist{display:flex;align-items:flex-end;gap:3px;height:70px;margin:4px 0 6px}
.hist div{flex:1;border-radius:2px 2px 0 0;min-height:3px;cursor:default}
.histx{display:flex;justify-content:space-between;gap:8px;font-size:10.5px;color:var(--dim);
 margin-bottom:8px}
@media (max-width:980px){.rcols{grid-template-columns:minmax(0,1fr)}}
@media (max-width:640px){.rstrip{grid-template-columns:repeat(2,minmax(0,1fr))}
.rstrip .cell:nth-child(odd){border-left:0}}
</style>"""
_LOWER_NOTE = re.compile(r"^(\w+): fair value fell to ")
_CUT_SINCE = re.compile(r"^(\w+): ESTIMATE CUT -- .* since (\S+?)\.")
# Held back: the planner's note cut to one line; the full note stays in the tooltip.
_SHORT_REASONS = (
    (r"under a cash deal at ([\d.]+); exit held at ([\d.]+)",
     lambda m: "cash deal at %s · exit %s" % (m.group(1), m.group(2))),
    (r"^top-up waits -- reported (\d{4}-\d\d-\d\d)",
     lambda m: "top-up waits for Finviz to post the %s report" % _short_day(m.group(1))),
    (r"new position, but waits -- reported (\d{4}-\d\d-\d\d)",
     lambda m: "new buy waits for Finviz to post the %s report" % _short_day(m.group(1))),
    (r"^top-up of (\d+) sh deferred to the next run",
     lambda m: "%s sh top-up waits a run · buy cap" % m.group(1)),
    (r"^one share at ([\d.]+) is more than a ([\d.]+) slot",
     lambda m: "one share (%s) is more than a slot" % m.group(1)),
    (r"^not in the \S+ snapshot", lambda m: "not in the snapshot · exit and top-up skipped"),
    (r"^no usable P/E", lambda m: "no usable P/E · fair value unknown"),
    (r"^a day sell placed earlier is still open", lambda m: "a day sell is still open"),
    (r"^no target_total", lambda m: "no slot size in the state file"),
)


def _short_reason(note: str, width: int = 52) -> str:
    for pat, fmt in _SHORT_REASONS:
        m = re.search(pat, note)
        if m:
            return fmt(m)
    head = re.split(r" -- |; |\. ", note, 1)[0].rstrip(".")
    return head if len(head) <= width else head[:width - 1].rstrip() + "…"


_SKIP_LABELS = ("slot room under one share", "buy already working",
                "above buy-below, room parked", "top-up under 10% of a slot, skipped")


def _orders_table(plan: dict, live: bool, tags: dict, news: dict, run_files: dict) -> tuple:
    """(html, rows): one row per order, each cancel folded into the order that replaces it."""
    rows = order_rows(plan, live, run_files)
    tags, news = tags or {}, news or {}
    out = []
    for r in rows:
        if r["kind"] == "cancel" and any(x["kind"] != "cancel" and x["ticker"] == r["ticker"]
                                         for x in rows):
            continue
        cx = next((x for x in rows if x["kind"] == "cancel" and x["ticker"] == r["ticker"]),
                  None) if r["kind"] != "cancel" else None
        flags = _tag_html(tags.get(r["ticker"], "")) + _flag_html(
            (news.get(r["ticker"]) or {}).get("flags") or [])
        if r["kind"] == "cancel":
            what, tif = "cancel", ""
        else:
            what = "%g sh @ $%.2f" % (r["shares"], r["price"])
            # GTC is the norm and goes unsaid; anything else (a thesis-break sale is GFD) shows
            tif = "" if r["tif"] == "good till cancelled" else r["tif"]
        why = _e(r["why"])
        full = r["why"] + (" — replaces the old order: " + cx["why"].replace(
            "Cancel the open order · ", "") if cx else "")
        full = _e(full)
        if cx:
            why += '<div class="osub">replaces the old order: %s</div>' % _e(
                cx["why"].replace("Cancel the open order · ", ""))
        status = r["status"].replace("placed · ", "")
        # the status shows only when it says something: an order that was placed and is
        # working is the normal case, and the strip already counts fills
        note = ("" if status == "working" else
                '<span class="pill %s">%s</span>' % (r["status_css"], _e(status)))
        # three lines in every row: ticker, the side, then news flags (blank when none)
        out.append('<tr><td class="nw"><b>%s</b><div class="otk"><span class="pill %s">%s</span>'
                   '%s</div><div class="ofl">%s</div></td>'
                   '<td class="nw oc">%s%s<div class="show-sm osub" style="white-space:normal">%s</div></td>'
                   '<td class="hide-sm oc"><div class="owhy" title="%s">%s</div></td>'
                   '<td class="num nw hide-sm">%s</td></tr>'
                   % (_e(r["ticker"]),
                      {"sell": "down", "buy": "accent", "cancel": "dim"}[r["kind"]],
                      {"sell": "Sell", "buy": "Buy", "cancel": "Cancel"}[r["kind"]], note, flags,
                      what, '<div class="osub">%s</div>' % _e(tif) if tif else "", why, full, why,
                      _dollars2(r["total"]) if r["total"] else ""))
    table = ('<table class="list ro"><tr><th>Stock</th><th class="oc">Order</th><th class="hide-sm oc">'
             'Why</th><th class="num hide-sm">Total</th></tr>%s</table>'
             % "".join(out)) if out else '<p class="muted">No orders.</p>'
    return table, rows


def _run_strip(plan: dict, rows: list, runs: list) -> str:
    sells = [r for r in rows if r["kind"] == "sell"]
    buys = [r for r in rows if r["kind"] == "buy"]
    n_cx = sum(1 for r in rows if r["kind"] == "cancel")
    filled = sum(1 for r in rows if r["status"].startswith(("filled", "partly")))
    day = plan.get("generated_for") or ""
    run = next((r for r in runs or [] if r["date"] == day), None)
    placed = any(r["placed"] for r in rows)
    cells = (
        ("Run", "%s ET" % run["start_et"] if run and run.get("start_et") else _e(day) or "—", "",
         "%s · %s" % (day, run["detail"].split(" · ")[-1]) if run else day),
        ("Orders", str(len(rows)), "", "%d cancel%s · %d sell%s · %d buy%s"
         % (n_cx, "" if n_cx == 1 else "s", len(sells), "" if len(sells) == 1 else "s",
            len(buys), "" if len(buys) == 1 else "s")),
        ("Sells if all fill", _dollars2(sum(r["total"] for r in sells)) if sells else "—",
         "", "%d exit%s %s" % (len(sells), "" if len(sells) == 1 else "s",
                                                   "working" if placed else "planned")),
        ("Buys reserved", _dollars2(sum(r["total"] for r in buys)) if buys else "—", "",
         ", ".join(r["ticker"] for r in buys) or "no buys"),
        ("Filled", "%d of %d" % (filled, len(sells) + len(buys)), "",
         ("so far" if filled else "none yet") if placed else "not sent"))
    return '<div class="card strip rstrip">%s</div>' % "".join(
        '<div class="cell"><div class="muted small">%s</div><div class="sv %s">%s</div>'
        '<div class="muted small">%s</div></div>' % (k, c, v, _e(sub)) for k, v, c, sub in cells)


def _run_watch(plan: dict) -> tuple:
    """(callouts, right-column cards) from the plan's positions and notes."""
    book = plan.get("positions") or []
    cut = [p for p in book if p.get("estimate_cut")]
    watch = [p for p in book if p.get("lower_needed") and p.get("fair") and p.get("exit_price")]
    watched = {p["ticker"] for p in watch}
    since = {}
    for n in plan.get("notes") or []:
        m = _CUT_SINCE.match(n)
        if m:
            since[m.group(1)] = m.group(2)
    callouts, held, skips = [], [], []
    for css, n in today_notes(plan):
        if "ESTIMATE CUT" in n and n.split(":")[0] in {p["ticker"] for p in cut}:
            continue
        m = _LOWER_NOTE.match(n)
        if m and m.group(1) in watched:
            continue
        head, _, rest = n.partition(": ")
        if css == "urgent":
            callouts.append('<div class="call"><b>%s.</b> %s</div>'
                            % (_e(head.capitalize() if head.isupper() and " " in head
                                  else head), _e(rest)))
        elif rest in _SKIP_LABELS:
            skips.append((head.split(", "), rest))
        else:
            held.append((head, rest))
    cards = []
    if cut:
        cards.append(
            '<div class="card"><h3>Estimate cuts<span>no top-ups while these hold; exits stay'
            '</span></h3><table class="list wl"><tr><th>Stock</th><th class="num">Forward EPS</th>'
            '<th class="num">Since</th></tr>%s</table></div>' % "".join(
                '<tr><td><b>%s</b></td><td class="num neg">%s</td><td class="num muted">%s</td></tr>'
                % (_e(p["ticker"]), _pct(p.get("estimate_change_pct") or 0),
                   _e(since[p["ticker"]]) if p["ticker"] in since else "")
                for p in sorted(cut, key=lambda p: p.get("estimate_change_pct") or 0)))
    if watch:
        rows = []
        for p in sorted(watch, key=lambda p: p["fair"] / p["exit_price"]):
            gap = (p["fair"] - p["exit_price"]) / p["exit_price"] * 100.0
            n, need = int(p.get("lower_count") or 0), int(p["lower_needed"])
            rows.append('<tr><td><b>%s</b></td><td class="num">%.2f</td><td class="num">%.2f</td>'
                        '<td class="num %s">%s</td><td class="num"><span class="dots" title="%d of '
                        '%d snapshots">%s</span></td></tr>'
                        % (_e(p["ticker"]), p["fair"], p["exit_price"],
                           "neg" if gap <= -3 else "muted", _pct(gap), n, need,
                           "".join('<i class="%s"></i>' % ("on" if i < n else "")
                                   for i in range(need))))
        cards.append('<div class="card"><h3>Exits under watch<span>lowered once 3%% under on %d '
                     'snapshots</span></h3><table class="list wl"><tr><th>Stock</th><th class="num">'
                     'Fair value</th><th class="num">Exit</th><th class="num">Gap</th><th '
                     'class="num">Run</th></tr>%s</table></div>'
                     % (int(watch[0]["lower_needed"]), "".join(rows)))
    if held or skips:
        # one line per name, the planner's full note on hover (2026-11-12)
        cards.append('<div class="card hbc"><h3>Held back<span>hover a name for the reason'
                     '</span></h3><table class="hbt">%s%s</table></div>' % (
            "".join('<tr><td><b title="%s">%s</b></td><td>%s</td></tr>'
                    % (_e(r), _e(h), _e(_short_reason(r))) for h, r in held),
            "".join('<tr class="muted"><td>%s</td><td>%s</td></tr>'
                    % (_e(" ".join(ts)), _e(why)) for ts, why in skips)))
    return "".join(callouts), "".join(cards)


# The run log shows as many rows as bring the left column level with the right one, so
# both columns end together; the rest sit behind "Show all runs". Off when the columns stack.
RUNS_FIT = """<script>(function(){
var cols=document.querySelector(".rcols"),log=document.getElementById("runlog");
if(!cols||!log)return;var L=cols.children[0],R=cols.children[1],
rows=[].slice.call(log.querySelectorAll("table tr")).slice(1),btn=document.getElementById("runmore"),all=false;
function nat(st){var h=0,c=st.children;for(var i=0;i<c.length;i++)h+=c[i].getBoundingClientRect().height;
return h+12*(c.length-1)}
function fit(){rows.forEach(function(r){r.style.display=""});log.style.flex="0 0 auto";
R.lastElementChild.style.flex="0 0 auto";
if(all||getComputedStyle(cols).gridTemplateColumns.split(" ").length<2){btn.hidden=!all;
log.style.flex="";R.lastElementChild.style.flex="";return}
var target=nat(R),n=rows.length;
while(n>5&&nat(L)>target){n--;rows[n].style.display="none"}
if(n<rows.length&&nat(L)<target){var d1=target-nat(L);rows[n].style.display="";
if(nat(L)-target<d1)n++;else rows[n].style.display="none"}
btn.hidden=n>=rows.length;log.style.flex="";R.lastElementChild.style.flex=""}
btn.onclick=function(){all=!all;btn.textContent=all?"Show fewer":"Show all runs";fit()};
fit();window.addEventListener("resize",fit)})()</script>"""


def _run_bars(runs: list) -> str:
    rs = list(reversed(runs))
    if not rs:
        return ""
    n = lambda r: int(re.match(r"(\d+)", r["detail"]).group(1)) if re.match(r"\d", r["detail"]) else 0
    mx = max(n(r) for r in rs) or 1
    bars = "".join('<div style="height:%.0f%%;background:var(--%s)" title="%s · %s ET · %s"></div>'
                   % (max(4, n(r) * 100.0 / mx), {"ok": "accent", "failed": "down"}.get(
                       r["outcome"], "warn"), _e(r["date"]), _e(r.get("start_et") or ""),
                      _e(r["detail"])) for r in rs)
    return ('<div class="hist">%s</div><div class="histx"><span>%s</span><span>orders per run · '
            'red = failed · hover a bar</span><span>%s</span></div>'
            % (bars, _e(rs[0]["date"]), _e(rs[-1]["date"])))


def runs_page(runs: list, live: bool = False, plan: dict = None, tags: dict = None,
              news: dict = None, run_files: dict = None) -> str:
    """The latest run (what it did on the left, what it is watching on the right) over the
    run log. The main page leaves the orders and notes out."""
    import web_theme
    rows_html = "".join(
        '<tr><td>%s</td><td>%s ET</td><td><span class="pill %s">%s</span></td><td>%s</td></tr>'
        % (_e(r["date"]), _e(r.get("start_et") or r["start"][:5]),
           {"ok": "up", "failed": "down"}.get(r["outcome"], "open"), _e(r["outcome"]),
           _e(r["detail"])) for r in runs)
    log = ('<div class="card" id="runlog"><h3>Agent runs<span>last %d · full logs in '
           '~/stock_agent_runs/&lt;date&gt;/run.log</span></h3>%s<table class="list"><tr><th>Date'
           '</th><th>Started</th><th>Outcome</th><th>Detail</th></tr>%s</table>'
           '<button class="fchip" id="runmore" hidden>Show all runs</button></div>'
           % (len(runs), _run_bars(runs),
              rows_html or '<tr><td colspan="4" class="muted">No runs recorded.</td></tr>'))
    if plan:
        table, rows = _orders_table(plan, live, tags, news, run_files)
        callouts, right = _run_watch(plan)
        body = (RUNS_STYLE + _run_strip(plan, rows, runs) + callouts
                + '<div class="rcols"><div class="rstack"><div class="card"><h3>Latest run'
                  '<span>snapshot %s</span></h3>%s</div>%s</div><div class="rstack">%s</div></div>'
                % (_e(plan.get("snapshot", "?")), table, log, right) + RUNS_FIT)
    else:
        body = RUNS_STYLE + log
    return web_theme.page("RH Agent · runs", "runs", body, crumb="Runs",
                          context=_long_date(plan.get("generated_for")) if plan else "",
                          status=_page_status(live))


def _page_status(live: bool) -> str:
    """The run status main() set for every page, or just LIVE / DRY RUN without it."""
    import web_theme
    return web_theme.STATUS or ('<span class="pill %s">%s</span>'
                                % ("live" if live else "dry", "LIVE" if live else "DRY RUN"))


def _long_date(iso) -> str:
    try:
        return datetime.date.fromisoformat(iso).strftime("%a %b %-d, %Y")
    except (TypeError, ValueError):
        return str(iso or "?")


def _now_et() -> str:
    from zoneinfo import ZoneInfo
    return datetime.datetime.now(ZoneInfo(MARKET_TZ)).strftime("%Y-%m-%d %H:%M ET")


def write_page(html_text: str, web_dir: str, name: str = "index.html") -> str:
    os.makedirs(web_dir, exist_ok=True)
    path = os.path.join(web_dir, name)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(html_text)
    os.replace(tmp, path)          # a reader never sees a half-written page
    return path


# --- CLI ----------------------------------------------------------------------------------------

def run_files(plan_path: str, plan: dict) -> dict:
    """The executor's results and the post-trade refetch, from the plan's own run dir."""
    if not plan_path:
        return {}
    d, day = os.path.dirname(os.path.abspath(plan_path)), plan.get("generated_for") or ""
    return {"results": _read(os.path.join(d, "results_%s.json" % day)),
            "orders_post": _read(os.path.join(d, "orders_%s-post.json" % day)),
            "fills_post": _read(os.path.join(d, "fills_%s-post.json" % day))}


def _latest_plan(runs_dir: str):
    hits = [h for h in glob.glob(os.path.join(runs_dir, "20*", "plan_20*.json"))]
    for h in sorted(hits, key=os.path.getmtime, reverse=True):
        try:
            with open(h) as fh:
                p = json.load(fh)
        except (OSError, ValueError):
            continue
        if p.get("positions") is not None:
            return h, p
    return None, None


def _gap(runs_dir: str, snapshot_dir: str, history: list) -> dict:
    """agent_gap's breakdown, or {} -- a bad plan file must not stop the page."""
    try:
        import agent_gap
        return agent_gap.compute(runs_dir, snapshot_dir, history)
    except Exception as e:                  # noqa: BLE001 -- the page matters more
        print("web: gap breakdown skipped: %s" % e, file=sys.stderr)
        return {}


def _save_gap(runs_dir: str, gap: dict) -> None:
    """gap.json for the Lab page, which reads it instead of rebuilding it on each view. An
    empty breakdown (it failed, or there is no data yet) leaves the last good one alone."""
    if not gap:
        return
    try:
        path = os.path.join(runs_dir, "gap.json")
        with open(path + ".tmp", "w") as fh:
            json.dump(gap, fh)
        os.replace(path + ".tmp", path)
    except OSError as e:
        print("web: gap.json not written: %s" % e, file=sys.stderr)


def _read(path):
    """JSON from an optional input, or None. A missing benchmark file must not stop the page."""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Render the value book web report.")
    ap.add_argument("--runs-dir", default=DEFAULT_RUNS)
    ap.add_argument("--plan", help="plan JSON; default is the newest in --runs-dir")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--failed", action="store_true", help="the run that produced this failed")
    ap.add_argument("--no-history", action="store_true", help="render without recording")
    ap.add_argument("--benchmarks", help="benchmarks_<date>.json from the fetch step")
    ap.add_argument("--fills", help="fills_<date>.json, to tell deposits from trades")
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"),
                    help="where agent_insider keeps its ledger")
    a = ap.parse_args(argv)

    try:
        if a.plan:
            with open(a.plan) as fh:
                plan = json.load(fh)
        else:
            a.plan, plan = _latest_plan(a.runs_dir)
        if not plan:
            print("web: no plan with a positions block to render", file=sys.stderr)
            return 0
        hist_path = os.path.join(a.runs_dir, "history.jsonl")
        # A failed run's report is drawn from whatever plan is newest, often an earlier
        # day's; then it shows the failure but writes no history. A run that failed after
        # deciding (2026-10-20: at the post-trade refetch) has today's plan, and records
        # today's row as usual.
        stale = a.failed and plan.get("generated_for") != datetime.date.today().isoformat()
        history = (load_history(hist_path) if a.no_history or stale
                   else record_history(hist_path, plan,
                                       bench_closes(_read(a.benchmarks),
                                                    plan.get("generated_for")),
                                       _read(a.fills)))
        try:
            import agent_status
            t = agent_status.timer_state()
            if t.get("next_dt"):
                from zoneinfo import ZoneInfo
                et = t["next_dt"].astimezone().astimezone(ZoneInfo(MARKET_TZ))
                nxt = "Next: %s ET" % et.strftime("%a %H:%M")
            else:
                nxt = ""
        except Exception:
            nxt = ""
        trades = []
        try:
            import agent_trades
            trades = agent_trades.closed_trades(agent_trades.update_ledger(
                os.path.join(a.runs_dir, "fills_ledger.json"), _read(a.fills)))
        except Exception as e:              # noqa: BLE001 -- the page matters more
            print("web: trade log skipped: %s" % e, file=sys.stderr)
        import web_theme
        import agent_earnings
        web_theme.STATUS = _status_line(recent_runs(a.runs_dir), nxt, a.live)
        page = render(plan, history, recent_runs(a.runs_dir), next_run=nxt, live=a.live,
                      failed=a.failed, now=_now_et(), trades=trades,
                      tags=insider_tags(plan, a.snapshot_dir),
                      news=news_by_ticker(plan, a.snapshot_dir),
                      analyst=_read(os.path.join(a.runs_dir, plan.get("generated_for") or "",
                                                 "analyst_%s.json"
                                                 % (plan.get("generated_for") or ""))),
                      alerts=deal_alerts(plan, a.snapshot_dir),
                      flags=red_flags(plan, a.snapshot_dir),
                      earnings=agent_earnings.load(a.runs_dir,
                                                   plan.get("generated_for") or ""))
        path = write_page(page, os.path.join(a.runs_dir, "web"))
        _save_gap(a.runs_dir, _gap(a.runs_dir, a.snapshot_dir, history))
        web = os.path.join(a.runs_dir, "web")
        tags = insider_tags(plan, a.snapshot_dir)
        news = news_by_ticker(plan, a.snapshot_dir)
        for name, html_text in (("trades.html", trades_page(trades, a.live)),
                                ("runs.html", runs_page(recent_runs(a.runs_dir, 40), a.live,
                                                        plan, tags, news,
                                                        run_files(a.plan, plan)))):
            write_page(html_text, web, name)
        try:
            import agent_brief
            asof, cands = agent_brief.top_ranked(plan, a.runs_dir, a.snapshot_dir,
                                                 os.path.join(os.getcwd(), "state_value.json"))
            write_page(rank_page(asof, cands, a.live), web, "rank.html")
        except Exception as e:              # noqa: BLE001 -- the main page matters more
            print("web: top 100 page skipped: %s" % e, file=sys.stderr)
        try:
            import agent_stock_page
            agent_stock_page.write_pages(a.runs_dir, web, plan, a.snapshot_dir, BOOK_BADGES)
        except Exception as e:              # noqa: BLE001 -- the main page matters more
            print("web: stock pages skipped: %s" % e, file=sys.stderr)
        try:
            import agent_analyst_page
            agent_analyst_page.write_pages(a.runs_dir, os.path.join(a.runs_dir, "web"))
        except Exception as e:              # noqa: BLE001 -- the main page matters more
            print("web: analyst pages skipped: %s" % e, file=sys.stderr)
        print("web: wrote %s (%d history point%s)" % (path, len(history),
                                                      "" if len(history) == 1 else "s"))
    except Exception as e:                   # never fail the run over the report
        print("web: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
