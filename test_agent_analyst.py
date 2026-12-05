#!/usr/bin/env python3
"""Tests for agent_analyst: the lockdown, the reply handling, and that it never fails."""

import json
import subprocess
import unittest

import agent_analyst as aa


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


GOOD = {"headline": "h", "observations": [], "watch": [], "questions": [],
        "rule_suggestions": [], "lab_requests": []}


class TestLockdown(unittest.TestCase):
    def test_the_session_has_no_tools_and_no_mcp(self):
        """PayBox moves money and rides on this account; the analyst must never see it."""
        cmd = aa.command("p")
        i = cmd.index("--tools")
        self.assertEqual(cmd[i + 1], "")
        for flag in ("--restricted", "--strict-mcp-config"):
            self.assertIn(flag, cmd)
        self.assertNotIn("--allowedTools", cmd)
        self.assertNotIn("--mcp-config", cmd)

    def test_the_briefing_goes_on_stdin_not_the_command_line(self):
        # 2026-10-20: "Argument list too long" once the briefing passed 128 KB.
        seen = {}
        out = json.dumps({"is_error": False, "structured_output": GOOD})
        aa.ask({"big": "x" * 300000}, False,
               runner=lambda cmd, **k: seen.update(cmd=cmd, **k) or R(0, out))
        self.assertTrue(all(len(a) < 100000 for a in seen["cmd"]))
        self.assertIn("x" * 1000, seen["input"])

    def test_structured_output_is_requested(self):
        cmd = aa.command("p")
        self.assertEqual(json.loads(cmd[cmd.index("--json-schema") + 1]), aa.SCHEMA)


class TestAsk(unittest.TestCase):
    def test_structured_output_is_returned(self):
        out = json.dumps({"is_error": False, "structured_output": GOOD})
        self.assertEqual(aa.ask({}, False, runner=lambda *a, **k: R(0, out)), GOOD)

    def test_failures_raise_analyst_error(self):
        for r in (R(1, "", "not logged in"), R(0, "not json"),
                  R(0, json.dumps({"is_error": True, "result": "x"})),
                  R(0, json.dumps({"structured_output": {"headline": "h"}}))):
            with self.assertRaises(aa.AnalystError):
                aa.ask({}, False, runner=lambda *a, _r=r, **k: _r)

    def test_own_token_is_used_when_set(self):
        env = aa.analyst_env({"AGENT_ANALYST_OAUTH_TOKEN": "t", "PATH": "/bin"})
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "t")
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", aa.analyst_env({"PATH": "/bin"}))
        seen = {}
        out = json.dumps({"is_error": False, "structured_output": GOOD})
        aa.ask({}, False, runner=lambda *a, **k: seen.update(k) or R(0, out))
        self.assertIn("env", seen)

    def test_timeout(self):
        def slow(*a, **k):
            raise subprocess.TimeoutExpired("claude", 1)
        with self.assertRaises(aa.AnalystError):
            aa.ask({}, False, runner=slow)

    def test_friday_is_weekly(self):
        self.assertTrue(aa.is_weekly("2026-10-09"))
        self.assertFalse(aa.is_weekly("2026-10-07"))

    def test_main_never_fails(self):
        self.assertEqual(aa.main(["--plan", "/nonexistent.json"]), 0)


if __name__ == "__main__":
    unittest.main()


class TestThesisNumbers(unittest.TestCase):
    def test_thesis_quotes_the_planner_settings(self):
        import agent_analyst as aa
        import agent_value as av
        import universe_screen as us
        self.assertIn("forward EPS at %g times" % us.TARGET_PE, aa.SYSTEM)
        self.assertIn("The %d equal slots" % av.SLOTS, aa.SYSTEM)
        self.assertNotIn("{TARGET_PE}", aa.SYSTEM)
        self.assertNotIn("{SLOTS}", aa.SYSTEM)
