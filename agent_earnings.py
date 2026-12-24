#!/usr/bin/env python3
"""Robinhood's earnings calendar for the plan's names, beside Finviz's dates. Report-only.

REPORT-ONLY (since 2026-12-24). No rule reads what this writes, and nothing here places,
holds or changes an order. The planner's dates still come from the Finviz snapshot, which
drops the year, keeps last quarter's date until the next one is posted, and can take days to
move its trailing EPS after a report. This is a second opinion: the date Robinhood has,
whether the company has confirmed it, and the actual EPS once it is out.

ONE READ-ONLY SESSION A RUN. The calendar takes a list of symbols and at most 31 days, so
one call covers DAYS_BACK days behind and the rest ahead. The tool name is spelled out in
full, as in agent_fetch. No order tool is in reach of this module.

A NAME THAT IS NOT LISTED proves nothing: either it has no report in the window or Robinhood
does not cover it. In the autumn 2026 season it had 22 of the book's 25 names.
"""

import argparse
import datetime
import json
import os
import sys

import agent_fetch as af
import agent_news

DAYS_BACK = 7
WINDOW_DAYS = 31                # the tool's limit for one call
OUT = "earnings_%s.json"


def tool(prefix: str = None) -> str:
    return (prefix or af.MCP_PREFIX) + "get_earnings_calendar"


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def check(pl: dict) -> dict:
    """An empty list is a normal answer; no list at all is a bad reply worth a retry."""
    if not isinstance((pl.get("data") or {}).get("results"), list):
        raise af.FetchError("earnings calendar payload has no results list")
    return pl


def finviz_days(plan: dict) -> dict:
    """{ticker: days to the Finviz earnings date} as the plan recorded it."""
    return {r["ticker"]: r["days_to_earnings"]
            for r in (plan.get("open_buys") or []) + (plan.get("positions") or [])
            if r.get("days_to_earnings") is not None}


def parse(pl: dict, plan: dict, day: str) -> list:
    """One row per report of a plan name inside the window, by date; bad rows are dropped."""
    base = datetime.date.fromisoformat(day)
    names, fv, out = set(agent_news.tickers_from_plan(plan)), finviz_days(plan), []
    for r in pl["data"]["results"]:
        try:
            t, rep, eps = r["symbol"], r["report"], r.get("eps") or {}
            dte = (datetime.date.fromisoformat(rep["date"]) - base).days
        except (KeyError, TypeError, ValueError):
            continue
        if t not in names or not -DAYS_BACK <= dte < WINDOW_DAYS - DAYS_BACK:
            continue
        fdate = (base + datetime.timedelta(days=fv[t])).isoformat() if t in fv else None
        out.append({"ticker": t, "date": rep["date"], "days_to_report": dte,
                    "timing": rep.get("timing"), "confirmed": rep.get("verified") is True,
                    "eps_estimate": _f(eps.get("estimate")), "eps_actual": _f(eps.get("actual")),
                    "finviz_date": fdate})
    return sorted(out, key=lambda r: (r["date"], r["ticker"]))


def collect(plan: dict, day: str, *, caller=af.call, tool_name: str = None, sleep=None) -> list:
    import time
    names = agent_news.tickers_from_plan(plan)
    if not names:
        return []
    start = datetime.date.fromisoformat(day) - datetime.timedelta(days=DAYS_BACK)
    pl = af._checked(caller, tool_name or tool(),
                     {"start_date": start.isoformat(), "days": WINDOW_DAYS, "symbols": names},
                     check, sleep or time.sleep)
    return parse(pl, plan, day)


def load(runs_dir: str, day: str) -> list:
    """The rows saved for `day`; [] if there are none. Never raises."""
    try:
        with open(os.path.join(runs_dir, day, OUT % day)) as fh:
            return json.load(fh).get("reports") or []
    except (OSError, ValueError, AttributeError, TypeError):
        return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Report-only: Robinhood's earnings calendar.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--mcp-prefix", default=af.MCP_PREFIX)
    a = ap.parse_args(argv)
    try:
        with open(a.plan) as fh:
            plan = json.load(fh)
        day = plan.get("generated_for") or datetime.date.today().isoformat()
        rows = collect(plan, day, tool_name=tool(a.mcp_prefix))
        path = os.path.join(os.path.dirname(os.path.abspath(a.plan)), OUT % day)
        with open(path, "w") as fh:
            json.dump({"date": day, "reports": rows}, fh, indent=1)
            fh.write("\n")
        print("earnings: %d name(s) checked, %d upcoming, %d reported in the last %d days"
              % (len(agent_news.tickers_from_plan(plan)),
                 sum(1 for r in rows if r["eps_actual"] is None and r["days_to_report"] >= 0),
                 sum(1 for r in rows if r["eps_actual"] is not None), DAYS_BACK))
    except Exception as e:                  # noqa: BLE001 -- advisory; never fail the run
        print("earnings: skipped (%s)" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
