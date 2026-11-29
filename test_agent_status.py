#!/usr/bin/env python3
"""Tests for agent_ui and agent_status.

The dashboard's job is to make "armed but producing nothing" impossible to mistake for
"working", so the cases that matter are the ones where something is quietly wrong: a
disarmed timer, a stale snapshot, a HALT file, a run that never finished.
"""

import datetime
import gzip
import json
import os
import tempfile
import unittest

import agent_status as ast
import agent_ui as ui


class _Stream:
    def __init__(self, tty=True, encoding="utf-8"):
        self._tty, self.encoding = tty, encoding

    def isatty(self):
        return self._tty


class TestStyle(unittest.TestCase):
    def test_colour_only_on_a_terminal(self):
        self.assertTrue(ui.Style(_Stream(tty=True)).colour)
        self.assertFalse(ui.Style(_Stream(tty=False)).colour)

    def test_no_color_env_is_honoured(self):
        os.environ["NO_COLOR"] = "1"
        try:
            self.assertFalse(ui.Style(_Stream(tty=True)).colour)
        finally:
            del os.environ["NO_COLOR"]

    def test_ascii_glyphs_when_the_encoding_is_not_utf8(self):
        st = ui.Style(_Stream(encoding="ANSI_X3.4-1968"))
        self.assertEqual(st.g, ui.ASCII_GLYPHS)
        self.assertTrue(all(ord(c) < 128 for v in st.g.values() for c in v))

    def test_everything_rendered_under_c_locale_is_ascii(self):
        """A non-ASCII byte into a C-locale pipe is a UnicodeEncodeError mid-run."""
        st = ui.Style(_Stream(tty=False, encoding="ascii"))
        text = st.header("capture") + st.rule() + st.verdict(True, "ok") + ui.bar(50, style=st)
        text.encode("ascii")

    def test_colour_is_dropped_when_off(self):
        st = ui.Style(_Stream(tty=False))
        self.assertEqual(st("hello", "red"), "hello")
        self.assertIn("\033[", ui.Style(_Stream(tty=True))("hello", "red"))


class TestDurations(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(ui.human_duration(0), "now")
        self.assertEqual(ui.human_duration(42), "42s")
        self.assertEqual(ui.human_duration(189), "3m 09s")
        self.assertEqual(ui.human_duration(7_500), "2h 05m")
        self.assertEqual(ui.human_duration(100_000), "1d 03h")

    def test_age_reads_as_past(self):
        self.assertEqual(ui.human_age(10), "just now")
        self.assertTrue(ui.human_age(3600).endswith("ago"))

    def test_bar_is_clamped(self):
        self.assertEqual(len(ui.bar(250, width=10)), 10)
        self.assertEqual(len(ui.bar(-40, width=10)), 10)


class TestTimerState(unittest.TestCase):
    def _runner(self, show_timer, show_service="ExecStart={}", rc=0):
        def run(cmd):
            class P:
                returncode = rc
                stdout = show_timer if ".timer" in cmd[3] else show_service
            return P()
        return run

    def test_armed_with_a_next_firing(self):
        t = ast.timer_state(runner=self._runner(
            "ActiveState=active\nNextElapseUSecRealtime=Mon 2026-10-05 13:46:02 MST\n"
            "LastTriggerUSec=n/a\n"))
        self.assertTrue(t["armed"])
        self.assertEqual(t["next_dt"].hour, 13)

    def test_epoch_microseconds_are_parsed_too(self):
        epoch = int(datetime.datetime(2026, 10, 5, 13, 46).timestamp() * 1e6)
        t = ast.timer_state(runner=self._runner(
            "ActiveState=active\nNextElapseUSecRealtime=%d\n" % epoch))
        self.assertEqual(t["next_dt"].hour, 13)

    def test_next_firing_is_computed_while_the_service_is_running(self):
        """Mid-run systemd reports no next elapse; the schedule still answers."""
        def run(cmd):
            class P:
                returncode = 0
                stdout = ""
            if cmd[0] == "systemd-analyze":
                P.stdout = "  Next elapse: Tue 2026-10-06 13:45:00 MST\n"
            elif "TimersCalendar" in cmd:
                P.stdout = "{ OnCalendar=Mon..Fri *-*-* 16:45:00 America/New_York ; " \
                           "next_elapse=n/a }"
            elif ".timer" in cmd[3]:
                P.stdout = "ActiveState=active\nNextElapseUSecRealtime=\n"
            return P()
        t = ast.timer_state(runner=run)
        self.assertEqual(t["next_dt"], datetime.datetime(2026, 10, 6, 13, 45))

    def test_a_disarmed_timer_is_reported_as_such(self):
        t = ast.timer_state(runner=self._runner("ActiveState=inactive\n"))
        self.assertFalse(t["armed"])

    def test_live_mode_is_read_from_the_unit_not_a_run(self):
        armed = "ActiveState=active\n"
        dry = ast.timer_state(runner=self._runner(armed, "ExecStart={ ... --account 1 }"))
        live = ast.timer_state(runner=self._runner(
            armed, "ExecStart={ ... --execute --yes-live }"))
        self.assertFalse(dry["live"])
        self.assertTrue(live["live"])

    def test_missing_systemd_is_not_a_crash(self):
        t = ast.timer_state(runner=self._runner("", rc=1))
        self.assertFalse(t["armed"])


class TestSnapshotState(unittest.TestCase):
    def _dir(self, days_old, total=3384):
        d = tempfile.mkdtemp()
        day = (datetime.date.today() - datetime.timedelta(days=days_old)).isoformat()
        with gzip.open(os.path.join(d, "universe_%s.json.gz" % day), "wt") as fh:
            json.dump({"schema": 3, "asof": day, "total_reported": total, "rows": []}, fh)
        return d

    def test_fresh_snapshot(self):
        s = ast.snapshot_state(self._dir(0))
        self.assertTrue(s["present"])
        self.assertEqual(s["age_days"], 0)
        self.assertFalse(s["stale"])
        self.assertEqual(s["total_reported"], 3384)

    def test_stale_snapshot_is_flagged(self):
        s = ast.snapshot_state(self._dir(9))
        self.assertTrue(s["stale"])

    def test_no_snapshots_at_all(self):
        self.assertFalse(ast.snapshot_state(tempfile.mkdtemp())["present"])


class TestRender(unittest.TestCase):
    PLAIN = ui.Style(_Stream(tty=False, encoding="ascii"))

    def _state(self, **over):
        s = {"now": datetime.datetime(2026, 10, 5, 9, 0),
             "timer": {"armed": True, "live": False,
                       "next_dt": datetime.datetime(2026, 10, 5, 13, 46), "last_dt": None},
             "run": {"dir": "/runs/2026-10-05", "date": "2026-10-05",
                     "plan": {"items": [], "refusals": [], "notes": [], "positions": [],
                              "account_value": 3287.1, "cash": 426.5},
                     "finished": True, "log_mtime": None},
             "snapshot": {"present": True, "asof": "2026-10-05", "age_days": 0,
                          "stale": False, "total_reported": 3384},
             "halt": False, "telegram": True}
        s.update(over)
        return s

    def test_countdown_to_the_next_run(self):
        t = ast.render(self._state(), self.PLAIN)
        self.assertIn("in 4h 46m", t)
        self.assertIn("13:46", t)

    def test_a_disarmed_timer_shouts(self):
        t = ast.render(self._state(timer={"armed": False, "live": False, "next_dt": None}),
                       self.PLAIN)
        self.assertIn("NOT armed", t)

    def test_live_mode_is_named(self):
        t = ast.render(self._state(timer={"armed": True, "live": True, "next_dt": None}),
                       self.PLAIN)
        self.assertIn("LIVE", t)

    def test_dry_run_is_named(self):
        self.assertIn("dry run", ast.render(self._state(), self.PLAIN))

    def test_halt_file_is_surfaced(self):
        self.assertIn("HALT", ast.render(self._state(halt=True), self.PLAIN))

    def test_missing_telegram_is_surfaced(self):
        self.assertIn("Telegram", ast.render(self._state(telegram=False), self.PLAIN))

    def test_stale_snapshot_is_surfaced(self):
        t = ast.render(self._state(snapshot={"present": True, "asof": "2026-09-29",
                                             "age_days": 6, "stale": True,
                                             "total_reported": 3384}), self.PLAIN)
        self.assertIn("6 days old", t)

    def test_a_refused_plan_reads_as_refused(self):
        st = self._state()
        st["run"]["plan"]["refusals"] = ["snapshot is 6 days old"]
        self.assertIn("refused", ast.render(st, self.PLAIN))

    def test_a_failed_run_reads_as_failed(self):
        st = self._state()
        st["run"]["failed"] = "fetch failed with rc=2"
        self.assertIn("FAILED", ast.render(st, self.PLAIN))

    def test_the_book_table_and_parked_cash(self):
        st = self._state()
        st["run"]["plan"]["positions"] = [
            {"ticker": "GPOR", "price": 154.99, "fair": 312.48, "vs_buy_below_pct": 33.9,
             "runway_pct": 101.6, "remaining": 56.11, "in_snapshot": True},
            {"ticker": "FRO", "price": 54.3, "fair": 67.0, "vs_buy_below_pct": -8.1,
             "runway_pct": 23.4, "remaining": 232.99, "in_snapshot": True}]
        t = ast.render(st, self.PLAIN)
        self.assertIn("GPOR", t)
        self.assertIn("312.48", t)
        self.assertIn("289 of slot targets not yet invested (2 holdings)", t)

    def test_thesis_breaks_are_shown(self):
        st = self._state()
        st["run"]["plan"]["notes"] = ["KSPI: THESIS BREAK -- ROE below floor"]
        self.assertIn("THESIS BREAK", ast.render(st, self.PLAIN))

    def test_no_run_yet(self):
        self.assertIn("no run yet", ast.render(self._state(run={}), self.PLAIN))

    def test_render_is_ascii_safe_without_unicode(self):
        ast.render(self._state(), self.PLAIN).encode("ascii")


class TestSystemScope(unittest.TestCase):
    def test_system_units_are_preferred_when_loaded(self):
        seen = []

        def run(cmd):
            seen.append(cmd)
            from unittest import mock
            out = "LoadState=loaded\n" if "LoadState" in cmd else "ActiveState=active\n"
            return mock.Mock(returncode=0, stdout=out)
        ast.timer_state(runner=run)
        self.assertFalse(any("--user" in c for c in seen))

    def test_user_units_when_no_system_timer(self):
        seen = []

        def run(cmd):
            seen.append(cmd)
            from unittest import mock
            out = "LoadState=not-found\n" if "LoadState" in cmd else "ActiveState=active\n"
            return mock.Mock(returncode=0, stdout=out)
        ast.timer_state(runner=run)
        self.assertTrue(all("--user" in c for c in seen[1:]))


if __name__ == "__main__":
    unittest.main()
