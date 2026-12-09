#!/usr/bin/env python3
"""Can Claude still reach Robinhood? One read-only call that answers it, early.

WHY. Every broker step -- fetch, execute, refetch -- runs through `claude -p` and the
claude.ai Robinhood connector, so it rides on the VM's regular Claude sign-in. On
2026-10-08 that sign-in stopped refreshing ("Failed to refresh OAuth token") between one
evening's run and the next morning, and `claude auth status` still said logged in. The
analyst has its own long-lived token now, but those tokens cannot reach claude.ai
connectors, so the broker steps cannot be moved off the regular sign-in.

So the sign-in is checked twice on market days:
  - in the morning, by its own timer, with --notify: a failure sends a Telegram message
    while there are hours left to run `claude auth login` before the 17:30 ET run;
  - first thing in the daily run, as the "auth" step: a failure stops the run before the
    four-minute capture, and the run's failure message names the step and the fix.

THE CHECK. get_accounts, read-only, through agent_fetch's own call path (same retries,
same environment with the analyst's token stripped), and the account number must appear
in the reply: a session that sees some Robinhood but not this account is not a pass.
"""

import argparse
import datetime
import sys

FIX = "Run `claude auth login` on the VM (ssh omarchy), then check again."
FIX_CONNECTOR = ("The sign-in works; the Robinhood connector did not load or answered badly. "
                 "Usually passes on the next try: start the run again "
                 "(sudo systemctl start stock-agent.service).")


ROUNDS = 3                 # each round is agent_fetch's own 4 tries, ~40s
ROUND_PAUSE_S = 30.0
SIGNIN_WORDS = ("oauth", "log in", "login", "logged in", "401", "authenticat", "credential",
                "sign in", "signed in")


def signin_ok(runner=None) -> bool:
    """Does a plain, tool-less Claude call work? Tells a lapsed sign-in from a connector
    that simply had not loaded yet."""
    import subprocess
    run = runner or subprocess.run
    try:
        import agent_fetch as af
        p = run(["claude", "-p", "reply with OK", "--tools", "", "--strict-mcp-config"],
                capture_output=True, text=True, timeout=90, cwd="/tmp", env=af._broker_env())
    except Exception:                       # noqa: BLE001
        return False
    return p.returncode == 0 and "OK" in (p.stdout or "")


def check(account: str, *, call=None, sleep=None, signin=None) -> tuple:
    """(ok, detail). Never raises.

    On 2026-10-12 the 16:45 check failed with the sign-in fine: four sessions in a row
    started before the Robinhood connector had loaded, and a later one re-typed a partial
    account list. So a failure is retried for a few rounds, and a final failure is only
    blamed on the sign-in when a tool-less call proves the sign-in is broken.
    """
    import time
    import agent_fetch as af
    call, sleep = call or af.call, sleep or time.sleep
    last = ""
    for i in range(ROUNDS):
        try:
            out = call(af.MCP_PREFIX + "get_accounts", {})
            if not account or account in str(out):
                return True, "Robinhood reachable; account %s visible" % account
            last = "Robinhood answered, but account %s was not in the reply" % account
        except Exception as e:              # noqa: BLE001 -- any failure is the answer
            last = str(e)[:300]
        if i < ROUNDS - 1:
            sleep(ROUND_PAUSE_S)
    if any(w in last.lower() for w in SIGNIN_WORDS) or not (signin or signin_ok)():
        return False, "SIGN-IN: " + last
    return False, "CONNECTOR: " + last


def fix_for(detail: str) -> str:
    return FIX if detail.startswith("SIGN-IN") else FIX_CONNECTOR


def message(detail: str) -> str:
    import agent_notify as an
    signin = detail.startswith("SIGN-IN")
    return ("<b>RH Agent: %s</b>\n%s\n\n<i>%s</i>"
            % ("Claude's sign-in has lapsed" if signin
               else "Robinhood connector not loading",
               an._esc(fix_for(detail)).replace("start the run again",
                                                "check again later or before 17:30 ET")
               if not signin else
               "Tonight's 17:30 ET run will fail at its first step.\n" + an._esc(FIX),
               an._esc(detail)))


CREDENTIALS = "~/.claude/.credentials.json"
WARN_DAYS = 3


def signin_expires(path: str = None):
    """When the sign-in itself runs out: the refresh token's expiry, as an aware datetime,
    or None when the file or the field is missing. Only that one field is read; the
    tokens are never touched or printed.

    Claude refreshes its short access token on its own, but the refresh token has a fixed
    end (about 29 days after `claude auth login` -- the 2026-12-09 login gave 2027-01-07),
    and past it only a new login works. That is what lapsed on 2026-12-09.
    """
    import json
    import os
    try:
        with open(os.path.expanduser(path or CREDENTIALS)) as fh:
            ms = json.load(fh)["claudeAiOauth"]["refreshTokenExpiresAt"]
        return datetime.datetime.fromtimestamp(ms / 1000).astimezone()
    except Exception:                       # noqa: BLE001 -- no date is not a failure
        return None


def expiry_warning(expires, now=None) -> str:
    """A one-line warning when the sign-in ends within WARN_DAYS, else ''."""
    if not expires:
        return ""
    now = now or datetime.datetime.now().astimezone()
    left = expires - now
    if left > datetime.timedelta(days=WARN_DAYS):
        return ""
    when = expires.strftime("%a %b %-d %H:%M %Z")
    if left.total_seconds() <= 0:
        return "Claude's sign-in expired %s." % when
    return ("Claude's sign-in expires %s (in %s). Run `claude auth login` on the VM "
            "(ssh omarchy) before then." % (when, _span(left)))


def _span(left) -> str:
    hours = int(left.total_seconds() // 3600)
    return "%d hours" % hours if hours < 48 else "%d days" % (hours // 24)


STATUS_FILE = "~/stock_agent_runs/web/auth.json"


def save_status(path: str, ok: bool, detail: str, now=None, expires=None) -> None:
    """The check's result where the web pages can read it: a failure turns their mode
    pill red within a page refresh. Never raises -- the check's exit code is what counts."""
    import json
    import os
    try:
        path = os.path.expanduser(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        when = now or datetime.datetime.now().astimezone()
        data = {"ok": ok, "signin": detail.startswith("SIGN-IN"), "detail": detail,
                "fix": "" if ok else fix_for(detail),
                "checked": when.strftime("%a %b %-d %H:%M %Z"),
                "signin_expires": expires.isoformat(timespec="minutes") if expires else None}
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except Exception as e:                  # noqa: BLE001
        print("auth: could not save %s: %s" % (path, e), file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check that Claude can reach Robinhood.")
    ap.add_argument("--account", required=True)
    ap.add_argument("--notify", action="store_true", help="send Telegram on failure")
    ap.add_argument("--date", help="override today, for tests")
    ap.add_argument("--any-day", action="store_true",
                    help="check even when the market is closed")
    ap.add_argument("--status-file", default=STATUS_FILE,
                    help="where to save the result for the web pages ('' to skip)")
    a = ap.parse_args(argv)

    if not a.any_day:
        import agent_daily
        today = datetime.date.fromisoformat(a.date) if a.date else datetime.date.today()
        if not agent_daily.is_market_day(today):
            print("auth: %s is not a market day; nothing to check" % today)
            return 0
    ok, detail = check(a.account)
    print("auth: %s -- %s" % ("ok" if ok else "FAILED", detail))
    expires = signin_expires()
    if expires:
        print("auth: sign-in good until %s" % expires.strftime("%a %b %-d %H:%M %Z"))
    if a.status_file:
        save_status(a.status_file, ok, detail, expires=expires)
    if ok:
        # A working sign-in can still be days from its end (2026-12-09): say so early,
        # every morning from WARN_DAYS out, until a new login moves the date.
        warn = expiry_warning(expires)
        if warn:
            print("auth: " + warn)
            if a.notify:
                try:
                    import agent_notify
                    agent_notify.send("<b>RH Agent: sign-in ending soon</b>\n"
                                      + agent_notify._esc(warn))
                except Exception as e:      # noqa: BLE001
                    print("auth: could not send Telegram: %s" % e, file=sys.stderr)
        return 0
    print("auth: " + fix_for(detail))
    if a.notify:
        try:
            import agent_notify
            agent_notify.send(message(detail))
        except Exception as e:              # noqa: BLE001 -- the exit code still tells
            print("auth: could not send Telegram: %s" % e, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
