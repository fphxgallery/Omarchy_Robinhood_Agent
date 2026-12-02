#!/usr/bin/env python3
"""Send the day's result to Telegram. Never fails the run.

WHY A DAILY MESSAGE EVEN WHEN NOTHING HAPPENED. The n8n capture died on 2026-09-29 and said
nothing, and nothing downstream could tell the difference between "the feed is fine and the
market was quiet" and "the feed has been dead for a week". A heartbeat that only speaks when
something is wrong has the same defect: silence means both "fine" and "dead". So this sends
on every run, and a quiet day says so explicitly.

WHY IT NEVER RAISES. Notification is the last step and the least important one: a Telegram
outage, a revoked token or a typo'd chat id must not turn a successful run into a failed
one, and must certainly not stop a reconcile. Every failure here is reported to the log and
swallowed. The run's exit code reflects the trading work, never the messaging.

CREDENTIALS come from the environment -- TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, read from
the same .env as the n8n key. None are stored here and none are logged: the token is
redacted out of every error message this module prints, because a failing HTTP call likes
to echo the URL it called and the token lives in that URL.
"""

import argparse
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.telegram.org"
# The positions table only lines up in a monospace font, which on Telegram means HTML mode
# and a <pre> block. Everything interpolated into the message is escaped on the way in.
PARSE_MODE = "HTML"
# The web report on the home network; the message is its phone-sized summary.
REPORT_URL = os.environ.get("AGENT_REPORT_URL", "http://localhost:8080")
MAX_MESSAGE = 4096          # Telegram's hard limit; longer messages are rejected outright
TRUNCATION_NOTE = "\n\n[truncated -- full report in the run directory]"


class NotifyError(Exception):
    """Reported, never raised past main(). Sending is not worth failing a run over."""


def _redact(text: str, token: str) -> str:
    return text.replace(token, "<token>") if token else text


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def positions_table(book: list, shared: set = frozenset()) -> str:
    """The web page's holdings table, narrowed to what fits a phone.

    WIDTH IS THE CONSTRAINT, not completeness. Telegram's monospace block wraps at about 45
    characters on a phone, and a wrapped row puts every value under the wrong heading. So
    this is 28 wide and carries the page's columns -- price, P&L, upside to the exit --
    sorted the same way, most upside first. A dot marks a name sharing an industry.
    """
    if not book:
        return ""
    lines = ["%-6s%8s%7s%7s" % ("", "price", "P&L", "exit")]
    for b in sorted(book, key=lambda b: -(b.get("runway_pct") or -999)):
        name = b["ticker"][:5] + ("•" if b["ticker"] in shared else "")
        if not b.get("in_snapshot", True):
            # Starred, not blanked: a holding the snapshot lacks is unmanaged that day.
            lines.append("%-6s%8s%7s%7s" % (b["ticker"][:5] + "*", "-", "-", "-"))
            continue
        pl = b.get("pnl_pct")
        lines.append("%-6s%8.2f%7s%7s"
                     % (name, b["price"], "-" if pl is None else
                        "0.0%" if round(pl, 1) == 0 else "%+.1f%%" % pl,
                        "-" if b.get("runway_pct") is None else "%+.0f%%" % b["runway_pct"]))
    return "<pre>" + _esc("\n".join(lines)) + "</pre>"


def _results(run_dir: str) -> dict:
    """The executor's results file for this run, or {} if there is none to read."""
    if not run_dir:
        return {}
    import glob
    hits = sorted(glob.glob(os.path.join(run_dir, "results_*.json")),
                  key=os.path.getmtime)
    if not hits:
        return {}
    try:
        with open(hits[-1]) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def perf_line(perf: dict) -> str:
    """'Since 09-15: book -2.0% · SPY +2.3% · IWN -2.0%', or '' before there is a span."""
    if not perf or not perf.get("pct"):
        return ""
    return "Since %s: %s" % (_esc(perf["start"][5:]), " \u00b7 ".join(
        "%s %+.1f%%" % ("book" if k == "Book" else _esc(k), v)
        for k, v in perf["pct"].items()))


def closed_lines(trades: list) -> list:
    """One line per trade that closed since the last run: the outcome, not just the fill."""
    return ["  - %s %g sh: %+.2f (%+.1f%%) in %d days, %s"
            % (_esc(t["ticker"]), t["shares"], t["pnl"], t["return_pct"], t["days"],
               _esc(t["reason"])) for t in trades or []]


def _auth_hint(run_dir: str) -> str:
    """What the auth step's own log line says to do: log in, or just run it again."""
    text = ""
    try:
        with open(os.path.join(run_dir or "", "run.log"), errors="replace") as fh:
            text = fh.read()
    except OSError:
        pass
    if "auth: FAILED -- CONNECTOR" in text:
        return ("The sign-in works; the Robinhood connector did not load. Usually passes on a "
                "retry: <code>sudo systemctl start stock-agent.service</code> on the VM.")
    return ("Claude can't reach Robinhood: run <code>claude auth login</code> on the VM, then "
            "start the run again.")


def summarize(plan: dict, *, mode: str = "dry run", failed_step: str = None,
              run_dir: str = None, perf: dict = None, closed: list = None,
              history: list = None, trades: list = None, tags: dict = None,
              news: dict = None, deal_alerts: list = None, filing_flags: list = None) -> str:
    """One message: what the agent did, what it refused, and what wants a human.

    Ordered by what a reader needs first. A failed step comes before everything because the
    rest of the message describes a run that did not finish; refusals come before the plan
    because a refused plan was not executed however sensible its items look.
    """
    L = []
    if failed_step:
        L.append("<b>RUN FAILED</b> at %s" % _esc(failed_step))
        if failed_step == "auth":
            L.append(_auth_hint(run_dir))
        # A failed execute is the one failure where money may already have moved, so it
        # names exactly what the broker could not confirm and what was never sent.
        res = _results(run_dir)
        if res.get("unverified"):
            L.append("")
            L.append("<b>Sent but NOT confirmed at the broker:</b>")
            for u in res["unverified"]:
                L.append("  - %s %s: %s" % (_esc(u["action"]), _esc(u["ticker"]),
                                            _esc(u["problem"])))
            if res.get("not_sent"):
                L.append("<b>Not sent:</b> %s" % _esc(", ".join(
                    "%s %s" % (i["action"], i["ticker"]) for i in res["not_sent"])))
            L.append("<b>Check the account by hand before the next run.</b>")
        if run_dir:
            L.append("log: %s/run.log" % _esc(run_dir))
        return "\n".join(L)

    import agent_web as aw
    history, live, tags = history or [], mode == "live", tags or {}
    day = plan.get("generated_for", "?")
    try:
        nice = datetime.date.fromisoformat(day).strftime("%a %b %-d")
    except ValueError:
        nice = day
    L.append("<b>RH Agent \u00b7 %s</b> (%s)" % (_esc(nice), _esc(mode)))
    L.append("<b>%s</b>" % _esc(aw.verdict(plan, False, live)))

    # The page's four tiles, one line each.
    buys = aw.working_buys(plan, live)
    committed = sum(o["shares"] * o["price"] for o in buys)
    today = next((r for r in history if r.get("date") == day), {})
    note = aw.cash_note(today)
    L.append("Account %s%s" % (_dollars(plan.get("account_value", 0)),
                                " \u00b7 " + note if note else ""))
    line = perf_line(perf)
    if line:
        L.append(line)
    L.append("Free cash %s%s" % (_dollars(max(0.0, plan.get("cash", 0) - committed)),
                                 " \u00b7 %s held for buys" % _dollars(committed)
                                 if committed else ""))
    new = [o for o in buys if not o["held"]]
    L.append("Slots %d/%d%s" % (len(plan.get("positions") or []), aw.SLOT_COUNT,
                                " \u00b7 +%d buys pending" % len(new) if new else ""))
    age = plan.get("snapshot_age_days")
    if age not in (0, None):
        L.append("<b>Snapshot %s is %d days old</b>" % (_esc(plan.get("snapshot", "?")), age))
    L.append("")

    note = _analyst_note(run_dir, day)
    if note:
        L.append("<b>Analyst%s:</b> %s" % (" (weekly)" if note.get("kind") == "weekly" else "",
                                           _esc(note.get("headline", ""))))
        for w in (note.get("watch") or [])[:3]:
            L.append("  \u2022 %s: %s" % (_esc(w["ticker"]), _esc(w["why"])))
        n = len(note.get("rule_suggestions") or [])
        if n:
            L.append("  %d rule suggestion%s on the page" % (n, "" if n == 1 else "s"))
        L.append("")
    refusals = plan.get("refusals") or []
    if refusals:
        L.append("<b>REFUSED -- nothing executed:</b>")
        L += ["  - %s" % _esc(r) for r in refusals]
        L.append("")

    if closed:
        L.append("<b>Closed:</b>")
        L += closed_lines(closed)
        L.append("")

    # Today: the orders, then the notes folded the same way the page folds them.
    L.append("<b>Today</b>")
    day = plan.get("generated_for") or ""
    files = aw.run_files(os.path.join(run_dir, "plan_%s.json" % day), plan) if run_dir else {}
    rows = aw.order_rows(plan, mode == "live", files)
    if not rows:
        L.append("  No orders.")
    for it, r in zip(plan.get("items") or [], rows):
        if r["kind"] == "cancel":
            L.append("  %sCancel open order %s \u00b7 %s" % ("" if r["placed"] else "Plan: ",
                                                       _esc(r["ticker"]), _esc(r["status"])))
            continue
        L.append("  %s %g %s @ $%.2f%s \u00b7 $%s%s"
                 % ("Placed " + r["label"].lower() if r["placed"] else r["label"],
                    r["shares"], _esc(r["ticker"]), r["price"],
                    " " + it["time_in_force"].upper() if it.get("time_in_force") else "",
                    format(r["total"], ",.2f"),
                    " [%s]" % _esc(tags[r["ticker"]]) if r["ticker"] in tags else ""))
        # The two orders the agent decides on its own judgment have their reason bolded:
        # these are the ones a reader most needs to be able to second-guess.
        why = ("<b>%s</b>" if it.get("new_position") or it.get("reason") == "thesis_break"
               else "%s") % _esc(r["why"])
        L.append("    %s \u2014 %s" % (why, _esc(r["status"])))
    for cls, n in aw.today_notes(plan):
        L.append(("  \u2022 <b>%s</b>" if cls == "urgent" else "  \u2022 %s") % _esc(n))

    groups = aw.shared_industries(plan.get("positions") or [])
    table = positions_table(plan.get("positions") or [],
                            {t for _, ts in groups for t in ts})
    if table:
        L.append("")
        L.append(table)
    if new:
        L.append("Working: %s" % ", ".join("%s %g @ %.2f" % (_esc(o["ticker"]), o["shares"],
                                                              o["price"]) for o in new))
    if deal_alerts:
        L.append("<b>Deals</b>")
        L += ["  " + _esc(s) for s in deal_alerts]
    if filing_flags:
        L.append("<b>Filings</b>")
        L += ["  " + _esc(s) for s in filing_flags]
    lines = news_lines(plan, news or {})
    if lines:
        L.append("<b>News</b>")
        L += lines
    held_tags = [(t, g) for t, g in sorted(tags.items())
                 if t in {b["ticker"] for b in plan.get("positions") or []}]
    if held_tags:
        L.append("Insiders: %s" % ", ".join("%s %s" % (_esc(t), _esc(g)) for t, g in held_tags))
    if groups:
        L.append("\u2022 shares an industry: %s" % "; ".join(
            "%s (%s)" % (_esc(g), ", ".join(_esc(t) for t in ts)) for g, ts in groups))

    if trades:
        import agent_trades
        s_ = agent_trades.summary(trades)
        L.append("")
        L.append("Closed trades: %d \u00b7 %d won \u00b7 %+.2f"
                 % (s_["count"], s_["wins"], s_["pnl"]))
    L.append("")
    L.append(REPORT_URL)
    return "\n".join(L)


def _dollars(v) -> str:
    return "%s$%s" % ("-" if v < 0 else "", "{:,.0f}".format(abs(v)))


def _analyst_note(run_dir: str, day: str) -> dict:
    if not run_dir:
        return {}
    try:
        with open(os.path.join(run_dir, "analyst_%s.json" % day)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def news_lines(plan: dict, news: dict) -> list:
    """Only what needs reading: flagged headlines, and the headlines behind a big move.

    Every other headline stays on the web page; a phone message that lists them all stops
    being read.
    """
    import agent_news
    out = []
    moves = {b["ticker"]: b.get("change_pct") for b in plan.get("positions") or []}
    for t in sorted(news):
        s = news[t] or {}
        for r in (s.get("flagged") or [])[:2]:
            out.append("  %s [%s] %s" % (_esc(t), _esc("/".join(r["flags"])),
                                         _esc(r["headline"])))
        mv = moves.get(t)
        if mv is not None and abs(mv) >= agent_news.BIG_MOVE_PCT and not s.get("flagged"):
            heads = s.get("today") or []
            out.append("  %s %+.1f%% today: %s" % (_esc(t), mv, _esc(heads[0]["headline"])
                                                  if heads else "no headline on Finviz"))
    return out


def _news(plan: dict, snapshot_dir: str) -> dict:
    try:
        import agent_web
        return agent_web.news_by_ticker(plan, snapshot_dir)
    except Exception:                       # noqa: BLE001
        return {}


def _deal_alerts(plan: dict, snapshot_dir: str) -> list:
    """One line per name with a recent SEC deal filing and no deals.json entry, then one per
    stale deals.json entry."""
    try:
        import agent_filings as af
        import agent_news
        day = plan.get("generated_for") or ""
        led = af.load_ledger(os.path.join(snapshot_dir, af.LEDGER))
        deals = af.load_deals()
        return ([af.alert_text(t, fs) for t, fs in
                 af.alerts(led, agent_news.tickers_from_plan(plan), deals, day)]
                + [af.stale_text(t, why) for t, why in af.stale_deals(deals, plan, day)])
    except Exception:                       # noqa: BLE001
        return []


def _filing_flags(plan: dict, snapshot_dir: str) -> list:
    """One line per plan name with a red-flag SEC filing (report-only, 2026-12-02)."""
    try:
        import agent_filings as af
        return af.flag_lines(af.load_flags(snapshot_dir, plan.get("generated_for") or ""), plan)
    except Exception:                       # noqa: BLE001
        return []


def _tags(plan: dict, snapshot_dir: str) -> dict:
    try:
        import agent_web
        return agent_web.insider_tags(plan, snapshot_dir)
    except Exception:                       # noqa: BLE001 -- the message matters more
        return {}


def _dotenv(path: str = None) -> dict:
    """The repo's .env, for runs started by hand.

    systemd loads it through EnvironmentFile; a shell does not, and the first live run --
    started from a terminal on 2026-10-06 -- sent nothing. Only read, never exported.
    """
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    out = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[len("export "):].strip()
                out[k] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


def send(text: str, *, token: str = None, chat_id: str = None, timeout: int = 20,
         opener=None) -> bool:
    env = _dotenv()
    token = token or os.environ.get("TELEGRAM_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID") or env.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        raise NotifyError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set; nothing sent")

    if len(text) > MAX_MESSAGE:
        # Truncating inside a <pre> would leave the tag unclosed and Telegram rejects the
        # whole message for bad HTML, so the block is closed before the note is appended.
        text = text[:MAX_MESSAGE - len(TRUNCATION_NOTE) - 6]
        if text.count("<pre>") > text.count("</pre>"):
            text += "</pre>"
        text += TRUNCATION_NOTE

    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": PARSE_MODE,
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request("%s/bot%s/sendMessage" % (API, token), data=data,
                                 headers={"Content-Type":
                                          "application/x-www-form-urlencoded"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300] if hasattr(e, "read") else ""
        raise NotifyError(_redact("Telegram returned HTTP %s: %s" % (e.code, detail), token))
    except urllib.error.URLError as e:
        raise NotifyError(_redact("could not reach Telegram: %s" % e.reason, token))
    except ValueError as e:
        raise NotifyError("Telegram returned a non-JSON body: %s" % e)
    if not body.get("ok"):
        raise NotifyError("Telegram refused the message: %s"
                          % json.dumps(body)[:300])
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Send a run summary to Telegram.")
    ap.add_argument("--plan", help="plan JSON; omit when reporting a failure")
    ap.add_argument("--run-dir")
    ap.add_argument("--mode", default="dry run")
    ap.add_argument("--failed-step")
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    ap.add_argument("--print-only", action="store_true",
                    help="compose and print, send nothing")
    a = ap.parse_args(argv)

    plan = {}
    if a.plan and os.path.exists(a.plan):
        with open(a.plan) as fh:
            plan = json.load(fh)
    elif not a.failed_step:
        # No plan and no named failure still deserves a message: a silent run is the thing
        # this exists to prevent.
        a.failed_step = "unknown (no plan file was written)"

    perf, closed, history, trades = None, None, None, None
    if a.run_dir:
        # The report step ran first: it recorded today's history row and merged today's
        # fills into the ledger. Read the same files so message and page agree.
        runs = os.path.dirname(os.path.abspath(a.run_dir))
        try:
            import agent_web
            history = agent_web.load_history(os.path.join(runs, "history.jsonl"))
            perf = agent_web.performance(history)
            import agent_trades
            today = plan.get("generated_for") or ""
            prev = max((r["date"] for r in history if (r.get("date") or "") < today),
                       default="")
            trades = agent_trades.closed_trades(
                agent_trades.load_ledger(os.path.join(runs, "fills_ledger.json")))
            if prev:
                closed = agent_trades.closed_since(trades, prev, today)
        except Exception:                   # noqa: BLE001 -- the message matters more
            pass
    text = summarize(plan, mode=a.mode, failed_step=a.failed_step, run_dir=a.run_dir,
                     perf=perf, closed=closed, history=history, trades=trades,
                     tags=_tags(plan, a.snapshot_dir), news=_news(plan, a.snapshot_dir),
                     deal_alerts=_deal_alerts(plan, a.snapshot_dir),
                     filing_flags=_filing_flags(plan, a.snapshot_dir))
    if a.print_only:
        print(text)
        return 0
    try:
        send(text)
        print("telegram: sent %d chars" % len(text))
        return 0
    except NotifyError as e:
        print("telegram: %s" % e, file=sys.stderr)
        return 0        # deliberately 0: see the module docstring


if __name__ == "__main__":
    sys.exit(main())
