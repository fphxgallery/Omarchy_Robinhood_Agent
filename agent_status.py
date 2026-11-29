#!/usr/bin/env python3
"""What the agent is doing, what it last did, and when it runs next.

WHY THIS EXISTS. Between runs the agent is invisible: a timer that will fire in six hours
and a timer that was disabled last week look identical from a terminal. The n8n capture
taught that lesson expensively -- it was "running" for a week while producing nothing. So
this answers, in one screen, the questions you would otherwise have to ask four tools:

    is it armed, and when does it next fire        (systemd)
    did the last run work, and what did it decide  (the plan and the run log)
    what is the book, right now                    (the plan's positions block)
    is anything about to stop it working           (snapshot age, HALT, credentials)

IT READS, IT NEVER ACTS. No broker call, no order, no state write -- it opens files the run
already wrote and asks systemd for the timer. A dashboard that could change something would
be a dashboard you hesitate to leave open.
"""

import argparse
import datetime
import glob
import gzip
import json
import os
import re
import subprocess
import sys
import time

import agent_ui as ui

REPO = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RUNS = os.path.expanduser("~/stock_agent_runs")
DEFAULT_SNAPSHOTS = os.path.expanduser("~/stock_agent_snapshots")
UNIT = "stock-agent"
STALE_SNAPSHOT_DAYS = 5


# --- gathering ------------------------------------------------------------------------------

def timer_state(unit: str = UNIT, runner=None) -> dict:
    """{'armed', 'next_dt', 'last_dt', 'live'} from systemd, or armed=False if absent."""
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True,
                                                timeout=10))
    out = {"armed": False, "next_dt": None, "last_dt": None, "live": None}
    # System units since 2026-10-25 (a desktop logout had stopped the user manager and
    # with it the timers); user units before. Whichever has the timer loaded is asked.
    probe = run(["systemctl", "show", unit + ".timer", "-p", "LoadState"])
    scope = [] if "LoadState=loaded" in (probe.stdout or "") else ["--user"]
    p = run(["systemctl"] + scope + ["show", unit + ".timer",
             "-p", "NextElapseUSecRealtime", "-p", "LastTriggerUSec", "-p", "ActiveState"])
    if p.returncode != 0:
        return out
    fields = dict(l.split("=", 1) for l in p.stdout.splitlines() if "=" in l)
    out["armed"] = fields.get("ActiveState") == "active"
    for key, dst in (("NextElapseUSecRealtime", "next_dt"), ("LastTriggerUSec", "last_dt")):
        raw = (fields.get(key) or "").strip()
        if raw and raw not in ("n/a", "0"):
            out[dst] = _parse_systemd_time(raw)

    # While the service is running -- which includes the last line of every run -- systemd
    # reports no next elapse: the timer only re-arms once the service exits. The schedule
    # itself is still known, so the next firing is computed from it instead of shown as a
    # bare "armed".
    if out["armed"] and out["next_dt"] is None:
        cal = run(["systemctl"] + scope + ["show", unit + ".timer", "-p", "TimersCalendar",
                   "--value"])
        m = re.search(r"OnCalendar=(.+?)\s*;", cal.stdout or "") if cal.returncode == 0 else None
        if m:
            nxt = run(["systemd-analyze", "calendar", m.group(1)])
            hit = re.search(r"Next elapse:\s*(.+)", nxt.stdout or "") if nxt.returncode == 0 \
                else None
            if hit:
                out["next_dt"] = _parse_systemd_time(hit.group(1).strip())

    # Whether the unit would place orders is a property of the unit file, not of any run,
    # and it is the single most important thing on this screen.
    svc = run(["systemctl"] + scope + ["show", unit + ".service", "-p", "ExecStart"])
    if svc.returncode == 0:
        out["live"] = "--yes-live" in svc.stdout and "--execute" in svc.stdout
    return out


def _parse_systemd_time(raw: str):
    """systemd prints either a microsecond epoch or 'Mon 2026-10-05 13:46:02 MST'."""
    if raw.isdigit():
        return datetime.datetime.fromtimestamp(int(raw) / 1e6)
    m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", raw)
    if not m:
        return None
    return datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")


def latest_run(runs_dir: str) -> dict:
    """The newest run directory and what it contains."""
    dirs = sorted(d for d in glob.glob(os.path.join(runs_dir, "20*"))
                  if os.path.isdir(d))
    if not dirs:
        return {}
    d = dirs[-1]
    out = {"dir": d, "date": os.path.basename(d)}
    for key, pattern in (("plan", "plan_*.json"), ("results", "results_*.json")):
        hits = sorted(glob.glob(os.path.join(d, pattern)))
        hits = [h for h in hits if "fresh" not in os.path.basename(h)]
        if hits:
            try:
                with open(hits[-1]) as fh:
                    out[key] = json.load(fh)
            except (OSError, ValueError):
                pass
    log = os.path.join(d, "run.log")
    if os.path.exists(log):
        out["log_mtime"] = os.path.getmtime(log)
        with open(log) as fh:
            lines = fh.read().splitlines()
        out["log_tail"] = lines[-3:]
        out["failed"] = next((l for l in lines if "failed with rc=" in l), None)
        out["finished"] = any(l.endswith("done.") for l in lines)
    return out


def snapshot_state(snap_dir: str) -> dict:
    files = sorted(glob.glob(os.path.join(snap_dir, "universe_*.json.gz")))
    if not files:
        return {"present": False}
    newest = files[-1]
    asof = os.path.basename(newest)[len("universe_"):-len(".json.gz")]
    out = {"present": True, "path": newest, "asof": asof, "count": len(files),
           "bytes": os.path.getsize(newest)}
    try:
        age = (datetime.date.today() - datetime.date.fromisoformat(asof)).days
    except ValueError:
        age = None
    out["age_days"] = age
    out["stale"] = age is not None and age > STALE_SNAPSHOT_DAYS
    try:                                   # row count without decompressing the whole file
        with gzip.open(newest, "rt") as fh:
            head = fh.read(400)
        m = re.search(r'"total_reported":\s*(\d+)', head)
        out["total_reported"] = int(m.group(1)) if m else None
    except OSError:
        out["total_reported"] = None
    return out


def gather(runs_dir: str, snap_dir: str, repo: str = REPO, runner=None) -> dict:
    return {
        "now": datetime.datetime.now(),
        "timer": timer_state(runner=runner),
        "run": latest_run(runs_dir),
        "snapshot": snapshot_state(snap_dir),
        "halt": os.path.exists(os.path.join(repo, "HALT")),
        "telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN")
                         and os.environ.get("TELEGRAM_CHAT_ID")),
    }


# --- rendering --------------------------------------------------------------------------------

def render(state: dict, st: ui.Style = None, width: int = 48) -> str:
    st = st or ui.Style()
    now = state["now"]
    L = []

    mode = state["timer"].get("live")
    mode_txt = ("LIVE -- places orders" if mode else "dry run -- places nothing"
                if mode is not None else "mode unknown")
    L.append(st.header("value book", width))
    L.append("  %s  %s" % (st("mode", "grey"),
                           st(mode_txt, "red" if mode else "green")))

    t = state["timer"]
    if not t["armed"]:
        L.append("  %s  %s" % (st("next", "grey"), st("timer is NOT armed", "red")))
    elif t["next_dt"]:
        delta = (t["next_dt"] - now).total_seconds()
        L.append("  %s  %s  %s" % (st("next", "grey"),
                                   t["next_dt"].strftime("%a %H:%M"),
                                   st("in " + ui.human_duration(delta), "bold")))
    else:
        L.append("  %s  armed, no scheduled time" % st("next", "grey"))

    snap = state["snapshot"]
    if not snap.get("present"):
        L.append("  %s  %s" % (st("snap", "grey"), st("no snapshot captured", "red")))
    else:
        age = snap.get("age_days")
        txt = "%s (%s)" % (snap["asof"],
                           "today" if age == 0 else "%d day%s old" % (age, "" if age == 1
                                                                     else "s"))
        if snap.get("total_reported"):
            txt += ", %d names" % snap["total_reported"]
        L.append("  %s  %s" % (st("snap", "grey"),
                               st(txt, "red" if snap.get("stale") else "green")))

    run = state["run"]
    if not run:
        L.append("  %s  %s" % (st("last", "grey"), st("no run yet", "yellow")))
    else:
        plan = run.get("plan") or {}
        if run.get("failed"):
            verdict = st.verdict(False, "FAILED")
        elif plan.get("refusals"):
            verdict = st("%s refused" % st.g["warn"], "yellow")
        elif plan.get("items"):
            verdict = st.verdict(True, "%d order%s planned"
                                 % (len(plan["items"]),
                                    "" if len(plan["items"]) == 1 else "s"))
        elif run.get("finished"):
            verdict = st.verdict(True, "nothing to do")
        else:
            verdict = st("in progress", "yellow")
        when = (ui.human_age(time.time() - run["log_mtime"])
                if run.get("log_mtime") else run.get("date", "?"))
        L.append("  %s  %s  %s" % (st("last", "grey"), verdict, st(when, "grey")))
        if (run.get("results") or {}).get("results"):
            L.append("  %s  %d order(s) actually sent"
                     % (st("sent", "grey"), len(run["results"]["results"])))

    warn = []
    if state["halt"]:
        warn.append("HALT file present -- every run will refuse")
    if not state["telegram"]:
        warn.append("Telegram not configured in this shell")
    for w in warn:
        L.append("  %s %s" % (st(st.g["warn"], "yellow"), st(w, "yellow")))

    plan = (state["run"] or {}).get("plan") or {}
    book = plan.get("positions") or []
    if book:
        L.append("")
        L.append(st.header("book  %s  cash %.0f" % (
            ("%.0f" % plan.get("account_value", 0)), plan.get("cash", 0)), width))
        L.append(st("  %-5s %7s %7s %6s %6s %5s" % ("", "price", "fair", "vs bb",
                                                    "runway", "room"), "grey"))
        for b in book:
            if not b.get("in_snapshot", True):
                L.append("  %-5s %7s %7s %6s %6s %5s"
                         % (b["ticker"] + "*", "-", "-", "-", "-", "-"))
                continue
            if b.get("fair") is None:
                L.append("  %-5s %7.2f %7s %6s %6s %5s"
                         % (b["ticker"], b["price"], "-", "-", "-", "-"))
                continue
            vs, run_pct = b["vs_buy_below_pct"], b["runway_pct"]
            room = b.get("remaining")
            line = "  %-5s %7.2f %7.2f %s %s %5s" % (
                b["ticker"], b["price"], b["fair"],
                st("%+5.0f%%" % vs, "green" if vs > 0 else "red"),
                st("%+5.0f%%" % run_pct, "cyan"),
                "-" if room is None else "%.0f" % room)
            L.append(line)
        # Not "unspent": that read as idle cash on top of the balance, when it is the part
        # of the cash already earmarked for these holdings and short of a whole share.
        parked = sum(b.get("remaining") or 0 for b in book)
        if parked:
            n = sum(1 for b in book if (b.get("remaining") or 0) > 0)
            L.append(st("  %s %.0f of slot targets not yet invested (%d holding%s)"
                        % (st.g["dot"], parked, n, "" if n == 1 else "s"), "grey"))

    for n in (plan.get("notes") or []):
        if "THESIS BREAK" in n:
            L.append("  %s %s" % (st(st.g["warn"], "yellow"), st(n, "yellow")))

    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Show what the value agent is doing.")
    ap.add_argument("--runs-dir", default=DEFAULT_RUNS)
    ap.add_argument("--snapshot-dir", default=DEFAULT_SNAPSHOTS)
    ap.add_argument("--watch", nargs="?", type=float, const=5.0, default=None,
                    metavar="SECONDS", help="redraw every SECONDS (default 5)")
    ap.add_argument("--no-colour", action="store_true")
    a = ap.parse_args(argv)

    st = ui.Style(colour=False if a.no_colour else None)
    if a.watch is None:
        print(render(gather(a.runs_dir, a.snapshot_dir), st))
        return 0

    try:
        while True:
            frame = render(gather(a.runs_dir, a.snapshot_dir), st)
            # Home and clear-to-end rather than a full clear: a full clear flashes, and a
            # dashboard that flickers every five seconds is one you turn off.
            sys.stdout.write("\033[H\033[J" + frame + "\n")
            sys.stdout.write(st("\n  refreshing every %gs -- ctrl-c to stop\n" % a.watch,
                                "grey"))
            sys.stdout.flush()
            time.sleep(a.watch)
    except KeyboardInterrupt:
        print()
        return 0


if __name__ == "__main__":
    sys.exit(main())
