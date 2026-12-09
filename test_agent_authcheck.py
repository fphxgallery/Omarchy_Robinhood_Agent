import io
from contextlib import redirect_stdout
import unittest
from unittest import mock

import agent_authcheck as ac


class TestCheck(unittest.TestCase):
    def test_pass_needs_the_account_in_the_reply(self):
        ok, _ = ac.check("123456789", call=lambda t, a: {"data": [{"account_number":
                                                                    "123456789"}]})
        self.assertTrue(ok)
        ok, detail = ac.check("123456789", call=lambda t, a: {"data": [{"account_number":
                                                                         "1"}]}, sleep=lambda s: None, signin=lambda: True)
        self.assertFalse(ok)
        self.assertIn("not in the reply", detail)

    def test_only_the_read_only_tool_is_called(self):
        seen = []
        ac.check("1", call=lambda t, a: seen.append(t) or {"data": "1"})
        self.assertEqual(seen, ["mcp__claude_ai_robinhood__get_accounts"])

    def test_errors_are_a_failure_not_a_crash(self):
        def boom(t, a):
            raise RuntimeError("Failed to refresh OAuth token")
        ok, detail = ac.check("1", call=boom, sleep=lambda s: None, signin=lambda: True)
        self.assertFalse(ok)
        self.assertTrue(detail.startswith("SIGN-IN: "))          # the words say sign-in
        self.assertIn("OAuth", detail)

    def test_a_connector_that_loads_late_passes_on_a_later_round(self):
        replies = iter([RuntimeError("no JSON object in reply: isn't available in this "
                                     "session"), {"data": [{"account_number": "1"}]}])
        def call(t, a):
            r = next(replies)
            if isinstance(r, Exception):
                raise r
            return r
        ok, _ = ac.check("1", call=call, sleep=lambda s: None, signin=lambda: True)
        self.assertTrue(ok)

    def test_connector_failure_with_a_working_sign_in_is_not_blamed_on_it(self):
        def boom(t, a):
            raise RuntimeError("no JSON object in reply: isn't available in this session")
        ok, detail = ac.check("1", call=boom, sleep=lambda s: None, signin=lambda: True)
        self.assertTrue(detail.startswith("CONNECTOR: "))
        self.assertIn("start the run again", ac.fix_for(detail))
        ok, detail = ac.check("1", call=boom, sleep=lambda s: None, signin=lambda: False)
        self.assertTrue(detail.startswith("SIGN-IN: "))


class TestMain(unittest.TestCase):
    def setUp(self):
        import os
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.status = os.path.join(self.dir, "web", "auth.json")
        self.creds = os.path.join(self.dir, "credentials.json")
        p = mock.patch.object(ac, "CREDENTIALS", self.creds)
        p.start()
        self.addCleanup(p.stop)

    def _creds(self, days):
        import json
        import time
        with open(self.creds, "w") as fh:
            json.dump({"claudeAiOauth": {"accessToken": "secret", "refreshToken": "secret",
                                         "refreshTokenExpiresAt":
                                             (time.time() + days * 86400) * 1000}}, fh)

    def _saved(self):
        import json
        with open(self.status) as fh:
            return json.load(fh)

    def test_holiday_skips_the_check(self):
        with mock.patch.object(ac, "check") as c:
            self.assertEqual(ac.main(["--account", "1", "--date", "2026-11-26",
                                      "--status-file", self.status]), 0)
            c.assert_not_called()

    def test_failure_notifies_and_exits_1(self):
        sent = []
        with mock.patch.object(ac, "check", return_value=(False, "SIGN-IN: no JSON")), \
                mock.patch("agent_notify.send", side_effect=sent.append):
            self.assertEqual(ac.main(["--account", "1", "--any-day", "--notify",
                                      "--status-file", self.status]), 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("claude auth login", sent[0])
        saved = self._saved()                     # the web pages turn their pill red
        self.assertIs(saved["ok"], False)
        self.assertIs(saved["signin"], True)
        self.assertIn("claude auth login", saved["fix"])

    def test_success_sends_nothing(self):
        with mock.patch.object(ac, "check", return_value=(True, "ok")), \
                mock.patch("agent_notify.send") as s:
            self.assertEqual(ac.main(["--account", "1", "--any-day", "--notify",
                                      "--status-file", self.status]), 0)
            s.assert_not_called()
        self.assertIs(self._saved()["ok"], True)

    def test_a_sign_in_ending_within_three_days_warns(self):
        self._creds(2.5)
        sent = []
        out = io.StringIO()
        with mock.patch.object(ac, "check", return_value=(True, "ok")), \
                mock.patch("agent_notify.send", side_effect=sent.append), \
                redirect_stdout(out):
            self.assertEqual(ac.main(["--account", "1", "--any-day", "--notify",
                                      "--status-file", self.status]), 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("sign-in ending soon", sent[0])
        self.assertIn("in 2 days", sent[0])
        self.assertNotIn("secret", sent[0] + out.getvalue())
        self.assertTrue(self._saved()["signin_expires"])

    def test_a_sign_in_with_weeks_left_stays_quiet(self):
        self._creds(20)
        with mock.patch.object(ac, "check", return_value=(True, "ok")), \
                mock.patch("agent_notify.send") as s, redirect_stdout(io.StringIO()):
            ac.main(["--account", "1", "--any-day", "--notify", "--status-file", self.status])
            s.assert_not_called()

    def test_expiry_wording(self):
        import datetime
        now = datetime.datetime(2027, 1, 4, 8, 0).astimezone()
        self.assertEqual(ac.expiry_warning(None, now), "")
        self.assertEqual(ac.expiry_warning(now + datetime.timedelta(days=4), now), "")
        self.assertIn("in 3 days", ac.expiry_warning(now + datetime.timedelta(days=3), now))
        self.assertIn("expired", ac.expiry_warning(now - datetime.timedelta(hours=1), now))
        self.assertIsNone(ac.signin_expires(self.creds))      # no file: no date, no error

    def test_connector_failure_is_not_a_sign_out(self):
        with mock.patch.object(ac, "check", return_value=(False, "CONNECTOR: timeout")):
            ac.main(["--account", "1", "--any-day", "--status-file", self.status])
        self.assertIs(self._saved()["signin"], False)

    def test_an_unwritable_status_file_does_not_fail_the_check(self):
        with mock.patch.object(ac, "check", return_value=(True, "ok")):
            self.assertEqual(ac.main(["--account", "1", "--any-day",
                                      "--status-file", "/proc/nope/auth.json"]), 0)


if __name__ == "__main__":
    unittest.main()
