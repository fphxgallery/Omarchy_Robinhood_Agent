#!/usr/bin/env python3
"""One day's run: fetch, decide, execute, reconcile. Dry run unless told otherwise.

WHY A RUNNER AND NOT FOUR TIMERS. The four phases are a chain, and a chain needs somewhere
to stop. If the fetch fails, the planner must not run on yesterday's payloads; if the plan
is refused, the executor must not be reached at all; if nothing was placed, the reconcile
has nothing to do. Four independent timers would each fire regardless, and the failure mode
of that is the worst one available: a plan built from stale facts, executed.

WHY IT CHECKS THE CALENDAR. The timer fires on weekdays, which is not the same as market
days. On a holiday the snapshot is yesterday's and the broker has nothing new to say, so a
run would at best waste tokens and at worst place an order against a day that never traded.
The holiday list is maintained by hand below and will go stale; it is checked at the top of
every run so that going stale produces a wrong SKIP, never a wrong trade.

EVERYTHING IS WRITTEN DOWN. Each run gets a dated directory holding the payloads it fetched,
the plan it produced, the report, the executor's results and this log. A day you cannot
reconstruct afterwards is a day you cannot audit.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time

import agent_ui as ui

HALT_FILE = "HALT"

# NYSE holidays, hand-maintained. US market holidays are rule-based but the rules have
# exceptions (a Saturday holiday is observed on the preceding Friday, Good Friday moves with
# Easter), and a wrong date here costs one skipped day, so the list is written out rather
# than computed. CHECK THIS BEFORE EACH JANUARY -- when it runs out, every day looks like a
# market day again, which is why the staleness refusal downstream is the real safety net.
NYSE_HOLIDAYS = {
    # 2026
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    # 2027
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}
HOLIDAYS_THROUGH = "2027-12-31"


def is_market_day(d: datetime.date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in NYSE_HOLIDAYS


def holidays_are_stale(d: datetime.date) -> bool:
    return d.isoformat() > HOLIDAYS_THROUGH


class Step:
    """A command and what it means. Non-zero rc stops the chain unless `tolerate` says so."""

    def __init__(self, name, cmd, tolerate=()):
        self.name, self.cmd, self.tolerate = name, cmd, tolerate


def record_intent(state_path: str, plan_path: str, results_path: str, stamp: str,
                  log=print) -> int:
    """Write down WHY, for what the run just did, before reconcile records WHAT.

    Reconcile owns facts and cannot invent intent: a new position it finds would be filed
    "untracked" with no target, and so never be topped up, and a thesis-break sale would
    close with no record of the reason. So for each order the broker CONFIRMED -- nothing
    unverified is recorded as if it happened -- this adds the intent the plan carried:

      a new position becomes a "pending" record with its target and the reason it was
      chosen, which reconcile keeps while the buy works and promotes when it fills;
      a thesis-break sale appends the confirmed gates to the record's note.

    Returns how many records it touched. Backs the file up first, like every other writer.
    """
    import shutil
    with open(plan_path) as fh:
        plan = json.load(fh)
    with open(results_path) as fh:
        res = json.load(fh)
    confirmed = {(r["ticker"], r["action"]) for r in res.get("results") or []
                 if r.get("verified")}
    todo = [it for it in plan.get("items") or []
            if (it["ticker"], it["action"]) in confirmed
            and (it.get("new_position") or it.get("reason") == "thesis_break")]
    if not todo:
        return 0

    with open(state_path) as fh:
        state = json.load(fh)
    shutil.copy2(state_path, state_path + ".bak-intent-" +
                 datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    for it in todo:
        tkr = it["ticker"]
        if it.get("new_position"):
            state[tkr] = {
                "ticker": tkr, "strategy": "value", "status": "pending",
                "source": "agent_replacement", "target_total": it["target_total"],
                "sector": it.get("sector"), "first_run": stamp,
                "entry_type": "limit_at_close",
                "note": "Chosen by the agent %s for an empty slot. %s" % (stamp, it["rule"]),
            }
            log("  recorded new position %s (pending)" % tkr)
        else:
            rec = state.setdefault(tkr, {"ticker": tkr})
            rec["note"] = ((rec.get("note") or "") + " | SOLD ON THESIS BREAK %s: %s"
                           % (stamp, it["rule"])).strip(" |")
            log("  recorded thesis-break sale of %s" % tkr)
    with open(state_path, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return len(todo)


def next_firing() -> str:
    """When systemd will fire this next, for the line at the end of a run."""
    try:
        import agent_status
        t = agent_status.timer_state()
    except Exception:                      # a dashboard detail must never fail a run
        return ""
    if not t.get("armed"):
        return "timer is not armed"
    if not t.get("next_dt"):
        return "armed"
    delta = (t["next_dt"] - datetime.datetime.now()).total_seconds()
    return "next run %s (in %s)" % (t["next_dt"].strftime("%a %H:%M"),
                                    ui.human_duration(delta))


def run_steps(steps, log, env=None, st=None):
    """Run each step, streaming its output as it arrives.

    Line-by-line rather than subprocess.run's captured output, because the capture step
    walks eleven sectors over about four minutes and a buffered run shows nothing until it
    is over. Someone watching `journalctl -f` during a live run needs to see where it is,
    not learn afterwards. PYTHONUNBUFFERED is set for the same reason: a child writing to a
    pipe block-buffers by default, which would re-introduce exactly what this removes.
    """
    st = st or ui.Style()
    # LANG is forced because AgentOS runs the C locale: a child printing a non-ASCII
    # character into a pipe raises UnicodeEncodeError and takes the step with it, which is
    # a cosmetic choice turning into a failed run.
    child_env = dict(env or os.environ, PYTHONUNBUFFERED="1",
                     PYTHONIOENCODING="utf-8", LANG="C.UTF-8")
    for s in steps:
        log(st.header(s.name, 60))
        log(st("  $ " + " ".join(s.cmd), "grey"))
        started = time.time()
        p = subprocess.Popen(s.cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1, env=child_env)
        for line in p.stdout:
            log("  " + line.rstrip())
        p.wait()
        took = ui.human_duration(time.time() - started)
        if p.returncode != 0 and p.returncode not in s.tolerate:
            log(st.verdict(False, "%s failed with rc=%d after %s; stopping."
                           % (s.name, p.returncode, took)))
            return s.name, p.returncode
        if p.returncode:
            log(st("  %s %s declined (rc=%d) in %s"
                   % (st.g["warn"], s.name, p.returncode, took), "yellow"))
        else:
            log(st.verdict(True, "%s in %s" % (s.name, took)))
    return None, 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run one day of the value agent.")
    ap.add_argument("--account", required=True)
    ap.add_argument("--repo", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--runs-dir", default=os.path.expanduser("~/stock_agent_runs"))
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    ap.add_argument("--skip-capture", action="store_true",
                    help="plan from the newest existing snapshot instead of taking one")
    ap.add_argument("--date", help="override today, for backfills and tests")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--yes-live", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="run even when the calendar says the market was closed")
    a = ap.parse_args(argv)

    today = datetime.date.fromisoformat(a.date) if a.date else datetime.date.today()
    stamp = today.isoformat()
    run_dir = os.path.join(a.runs_dir, stamp)
    os.makedirs(run_dir, exist_ok=True)
    log_path = os.path.join(run_dir, "run.log")
    fh = open(log_path, "a")

    def log(msg):
        line = "%s  %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg)
        print(line)
        fh.write(line + "\n")
        fh.flush()

    st = ui.Style(stream=sys.stdout)
    started_run = time.time()
    log(st("%s value book %s %s" % (st.g["h"] * 3, stamp, st.g["h"] * 3), "bold", "cyan"))
    log("  run dir %s" % run_dir)

    if os.path.exists(os.path.join(a.repo, HALT_FILE)):
        log("HALT present in %s: doing nothing." % a.repo)
        return 0
    if holidays_are_stale(today):
        log("holiday list ends %s and today is later: every day now looks like a market "
            "day. Update NYSE_HOLIDAYS." % HOLIDAYS_THROUGH)
    if not is_market_day(today) and not a.force:
        log("%s is not a market day: nothing to do." % stamp)
        return 0

    py = sys.executable
    R = run_dir
    live = a.execute and a.yes_live
    ex_cmd = [py, "agent_execute.py",
              "--plan", "%s/plan_%s.json" % (R, stamp),
              "--positions", "%s/positions_%s.json" % (R, stamp),
              "--orders", "%s/orders_%s.json" % (R, stamp),
              "--portfolio", "%s/portfolio_%s.json" % (R, stamp),
              "--account", a.account,
              "--results-out", "%s/results_%s.json" % (R, stamp)]
    if a.execute:
        ex_cmd.append("--execute")
    if a.yes_live:
        ex_cmd.append("--yes-live")

    # First of all: every broker step rides on Claude's regular sign-in, and a lapsed one
    # should stop the run in seconds, before the capture, with a message naming the fix.
    steps = [Step("auth", [py, "agent_authcheck.py", "--account", a.account, "--any-day"])]
    if not a.skip_capture:
        # Step zero, and first for a reason: everything downstream reasons from the
        # snapshot, so a failed capture must stop the run before the planner reads an older
        # one. --skip-if-present makes a re-run on the same day cheap rather than another
        # 170 pages against Finviz.
        steps.append(Step("capture", [py, "agent_capture.py",
                                      "--out-dir", a.snapshot_dir,
                                      "--date", stamp, "--skip-if-present"]))
        # Report-only and never fatal: agent_insider exits 0 even when Finviz refuses.
        steps.append(Step("insider", [py, "agent_insider.py",
                                      "--snapshot-dir", a.snapshot_dir]))
    steps += [
        Step("fetch", [py, "agent_fetch.py", "--account", a.account, "--out-dir", R,
                       "--date", stamp]),
        # rc=1 means the planner refused; that is a complete, correct outcome and the chain
        # continues to the executor, which will refuse in turn and say why.
        Step("decide", [py, "agent_value.py",
                        "--positions", "%s/positions_%s.json" % (R, stamp),
                        "--orders", "%s/orders_%s.json" % (R, stamp),
                        "--portfolio", "%s/portfolio_%s.json" % (R, stamp),
                        "--state", "state_value.json",
                        "--snapshot-dir", a.snapshot_dir,
                        "--fills", "%s/fills_%s.json" % (R, stamp),
                        "--run-date", stamp,
                        "--plan-out", "%s/plan_%s.json" % (R, stamp),
                        "--report-out", "%s/report_%s.md" % (R, stamp)],
             tolerate=(1,)),
        # rc=2 is the executor refusing, which is an outcome, not a crash.
        Step("execute", ex_cmd, tolerate=(2,)),
    ]

    failed, rc = run_steps(steps, log, env=dict(os.environ, PWD=a.repo))
    os.chdir(a.repo)

    plan_path = "%s/plan_%s.json" % (R, stamp)
    mode = "live" if live else "dry run"

    def web_cmd(failed_step=None):
        web = [py, "agent_web.py", "--runs-dir", a.runs_dir,
               "--snapshot-dir", a.snapshot_dir]
        if os.path.exists(plan_path):
            web += ["--plan", plan_path]
        for flag, name in (("--benchmarks", "benchmarks"), ("--fills", "fills")):
            path = "%s/%s_%s.json" % (R, name, stamp)
            if os.path.exists(path):
                web += [flag, path]
        if live:
            web.append("--live")
        if failed_step:
            web.append("--failed")
        return web

    def notify(failed_step=None):
        """Always last, always best-effort. Both steps exit 0 whatever happens.

        The web report is rendered first so the Telegram message and the page describe the
        same run; on a failure it is marked failed rather than left showing yesterday's
        verdict as if it were today's.
        """
        web = web_cmd(failed_step)
        cmd = [py, "agent_notify.py", "--run-dir", R, "--mode", mode,
               "--snapshot-dir", a.snapshot_dir]
        if failed_step:
            cmd += ["--failed-step", failed_step]
        if os.path.exists(plan_path):
            cmd += ["--plan", plan_path]
        steps = [Step("report", web), Step("notify", cmd)]
        if os.path.exists(plan_path):
            # Report-only headlines for the plan's names, then the analyst's note on
            # everything; both advisory, both exit 0 whatever happens.
            analyst = [py, "agent_analyst.py", "--plan", plan_path, "--runs-dir", a.runs_dir,
                       "--snapshot-dir", a.snapshot_dir]
            if live:
                analyst.append("--live")
            steps[0:0] = [Step("news", [py, "agent_news.py", "--plan", plan_path,
                                        "--snapshot-dir", a.snapshot_dir]),
                          Step("filings", [py, "agent_filings.py", "--plan", plan_path,
                                           "--snapshot-dir", a.snapshot_dir]),
                          # Report-only: the put each new buy could be sold as instead.
                          Step("options", [py, "agent_options.py", "--plan", plan_path,
                                           "--runs-dir", a.runs_dir]),
                          # Report-only: Robinhood's earnings dates beside Finviz's.
                          Step("earnings", [py, "agent_earnings.py", "--plan", plan_path]),
                          Step("analyst", analyst),
                          # Replays the analyst queued (Fridays) or the lab page left
                          # waiting; read-only, seconds each, results in the next briefing.
                          Step("lab", [py, "agent_replay.py", "--run-queue"])]
        run_steps(steps, log)

    if failed:
        log("run stopped at %s." % failed)
        notify(failed_step=failed)
        return 1

    # Reconcile only after a live run that actually sent something: in dry run nothing moved,
    # and rewriting state from a day that placed no orders only adds noise to the file.
    placed = False
    res_path = "%s/results_%s.json" % (R, stamp)
    if live and os.path.exists(res_path):
        with open(res_path) as rf:
            placed = bool(json.load(rf).get("results"))
    if placed:
        log("orders were sent; recording intent, then refetching and reconciling.")
        try:
            record_intent(os.path.join(a.repo, "state_value.json"), plan_path, res_path,
                          stamp, log)
        except Exception as e:           # intent is worth having, not worth a failed run
            log("  could not record intent: %s -- reconcile will file new names as "
                "untracked" % e)
        post = [
            Step("refetch", [py, "agent_fetch.py", "--account", a.account, "--out-dir", R,
                             "--date", stamp + "-post"]),
            Step("reconcile", [py, "portfolio_reconcile.py",
                               "--positions", "%s/positions_%s-post.json" % (R, stamp),
                               "--orders", "%s/orders_%s-post.json" % (R, stamp),
                               "--state", "state_value.json", "--apply"]),
        ]
        failed, rc = run_steps(post, log)
        if failed:
            log("post-trade step %s failed; state file may lag the broker." % failed)
            notify(failed_step=failed)
            return 1
    else:
        log("nothing was sent%s; skipping the reconcile."
            % ("" if live else " (dry run)"))

    notify()
    log(st.verdict(True, "done in %s" % ui.human_duration(time.time() - started_run)))
    # The report was drawn before that line existed, so the Runs page showed this run as
    # "running" until the next run redrew it (2026-10-15). Redraw once more, now that the
    # log says done; --no-history, so the day's row is not recorded twice.
    subprocess.run(web_cmd() + ["--no-history"], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env=dict(os.environ, PYTHONIOENCODING="utf-8",
                                                       LANG="C.UTF-8"))
    nxt = next_firing()
    if nxt:
        log(st("  " + nxt, "grey"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
