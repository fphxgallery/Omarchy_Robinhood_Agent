#!/usr/bin/env python3
"""Tests for the lab page, the analyst's lab requests and the web server's lab endpoints."""

import gzip
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import redirect_stdout
from unittest import mock

import agent_analyst as aa
import agent_lab as al
import agent_replay as ar
import web_serve

DATES = ["2026-10-%02d" % d for d in range(1, 29)]


class LabDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = self.tmp.name
        self.lab = os.path.join(self.runs, "lab")
        os.makedirs(self.lab)
        with gzip.open(os.path.join(self.lab, ar.HISTORY_FILE), "wt") as fh:
            json.dump({d: [] for d in DATES}, fh)
        self.empty_snaps = mock.patch.object(ar, "SNAP_DIR", os.path.join(self.runs, "none"))
        self.empty_snaps.start()

    def tearDown(self):
        self.empty_snaps.stop()
        self.tmp.cleanup()


class TestFormToRequest(unittest.TestCase):
    def test_maps_fields(self):
        req = al.form_to_request({"s_target_pe": "14", "s_slots": "", "f_ranking": "mf",
                                  "from": "2026-10-01", "label": "x", "evil": "1",
                                  "source": "analyst"})
        self.assertEqual(req, {"settings": {"target_pe": "14"}, "formulas": {"ranking": "mf"},
                               "from": "2026-10-01", "label": "x", "source": "owner"})


class TestPage(LabDir):
    def test_empty_lab_renders_form_live_settings_and_decisions(self):
        with open(os.path.join(self.runs, "rule_decisions.json"), "w") as fh:
            json.dump([{"rule": "max_per_sector <b>", "status": "declined",
                        "decided_on": "2026-11-07", "note": "n"}], fh)
        page = al.render(self.lab)
        self.assertIn('action="/lab/queue"', page)
        self.assertIn('name="s_target_pe" value="12.5"', page)
        self.assertIn("<b>live 12.5</b>", page)    # live values sit on the form's labels
        self.assertIn('data-name="Magic Formula + sector trend"', page)
        self.assertIn('id="lab-reset"', page)
        self.assertNotIn("<h3>Live settings", page)  # no separate card any more
        self.assertIn("No replay has finished yet", page)
        self.assertIn("max_per_sector &lt;b&gt;", page)
        self.assertIn('class="on"', page)          # the Lab nav entry is active
        self.assertNotIn("location.reload", page)

    def test_result_log_queue_and_errors(self):
        rid, _ = ar.enqueue({"settings": {"target_pe": 14}}, self.lab, snaps_dates=DATES)
        page = al.render(self.lab, errors=["Target P/E must be 6 to 25"])
        self.assertIn("Target P/E must be 6 to 25", page)
        self.assertIn("queued", page)
        self.assertIn("location.reload", page)
        res = {"request": {"id": "r1", "source": "analyst", "question": "why <x>"},
               "status": "done", "change": "Target P/E 12.5 → 14", "verdict": "better",
               "diff_pts": 3.74, "live": {"return_pct": -2.58, "from": DATES[0],
                                          "to": DATES[-1], "days": 28,
                                          "max_drawdown_pct": -10, "avg_cash_pct": 40,
                                          "avg_slots_filled": 15, "buys": 4, "sells": 1},
               "variant": {"return_pct": 1.16}, "curve": [[DATES[0], 1, 1], [DATES[1], 2, 3]],
               "names": [{"ticker": "ECO", "live": 0, "variant": 170, "diff": 170}]}
        os.makedirs(os.path.join(self.lab, "results"))
        with open(os.path.join(self.lab, "results", "r1.json"), "w") as fh:
            json.dump(res, fh)
        page = al.render(self.lab, result_id="r1")
        for bit in ("+3.74 points", "pill better", "why &lt;x&gt;", "ECO", "<polyline"):
            self.assertIn(bit, page)
        # An id with a path in it is ignored, not opened.
        self.assertIn("No replay has finished yet", al.render(self.lab, result_id="../r1"))

    def test_enqueue_cli(self):
        with mock.patch("sys.stdin", io.StringIO(json.dumps({"s_target_pe": "14"}))):
            out = io.StringIO()
            with redirect_stdout(out):
                al.main(["enqueue", "--lab-dir", self.lab])
        got = json.loads(out.getvalue())
        self.assertTrue(got["id"])
        self.assertEqual(got["errors"], [])


class TestAnalystQueue(LabDir):
    REQ = {"label": "pe 14", "question": "q", "settings": {"target_pe": 14},
           "fair_value": "min_eps_pe", "ranking": "mf_trend"}

    def test_requests_are_queued_with_their_outcome(self):
        with mock.patch.object(ar, "snapshot_dates", return_value=DATES):
            out = aa.queue_lab([self.REQ, dict(self.REQ, settings={"target_pe": 999})],
                               self.runs, [], "2026-12-04")
        self.assertTrue(out[0]["id"])
        self.assertIsNone(out[1]["id"])
        self.assertIn("must be", out[1]["errors"][0])
        q = ar.queued(self.lab)
        self.assertEqual([(r["source"], r["settings"]) for r in q],
                         [("analyst", {"target_pe": 14.0})])

    def test_any_day_may_ask_but_only_twice_a_week(self):
        with mock.patch.object(ar, "snapshot_dates", return_value=DATES):
            tue = aa.queue_lab([self.REQ], self.runs, [], "2026-12-08")
            wed = aa.queue_lab([dict(self.REQ, settings={"target_pe": 13})], self.runs, [],
                               "2026-12-09")
            fri = aa.queue_lab([dict(self.REQ, settings={"target_pe": 11})], self.runs, [],
                               "2026-12-11")
            mon = aa.queue_lab([dict(self.REQ, settings={"target_pe": 11})], self.runs, [],
                               "2026-12-14")
        self.assertTrue(tue[0]["id"] and wed[0]["id"] and mon[0]["id"])
        self.assertIsNone(fri[0]["id"])
        self.assertIn("this week are used", fri[0]["errors"][0])
        self.assertEqual(len(ar.queued(self.lab)), 3)

    def test_schema_offers_exactly_the_lab_options(self):
        props = aa.SCHEMA["properties"]["lab_requests"]["items"]["properties"]
        self.assertEqual(set(props["settings"]["properties"]), set(ar.SETTINGS))
        self.assertEqual(props["ranking"]["enum"], list(ar.FORMULAS["ranking"]))


class TestBriefing(LabDir):
    def test_results_and_options_every_day(self):
        import agent_brief
        ar._append_log(self.lab, {"id": "a", "status": "done", "finished": "2026-12-04T18:00",
                                  "verdict": "better", "diff_pts": 2.0, "source": "analyst"})
        ar._append_log(self.lab, {"id": "old", "status": "done",
                                  "finished": "2026-11-01T18:00"})
        daily = agent_brief.lab(self.runs, "2026-12-07")
        self.assertEqual([e["id"] for e in daily["recent_results"]], ["a"])
        self.assertEqual(daily["options"]["requests_left_this_week"], ar.MAX_ANALYST_PER_WEEK)
        ar._append_log(self.lab, {"id": "b", "status": "done", "source": "analyst",
                                  "asked": "2026-12-08", "finished": "2026-12-08T18:00"})
        weekly = agent_brief.lab(self.runs, "2026-12-11")
        opts = weekly["options"]
        self.assertEqual(opts["requests_left_this_week"], ar.MAX_ANALYST_PER_WEEK - 1)
        self.assertEqual(opts["settings"]["target_pe"]["live"], 12.5)
        self.assertEqual(opts["max_requests_per_week"], ar.MAX_ANALYST_PER_WEEK)
        self.assertEqual(opts["snapshots"], len(DATES))
        self.assertEqual([e["finished"][:10] for e in weekly["all_results"]],
                         ["2026-12-04", "2026-11-01", "2026-12-08"])
        self.assertEqual(len(daily["all_results"]), 2)


class TestWebServe(LabDir):
    def setUp(self):
        super().setUp()
        self.web = os.path.join(self.runs, "web")
        os.makedirs(self.web)
        with open(os.path.join(self.web, "index.html"), "w") as fh:
            fh.write("hello")
        web_serve.Handler.lab_dir = self.lab
        import functools
        import http.server
        self.srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(web_serve.Handler, directory=self.web))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.ran = []
        self.patch = mock.patch.object(web_serve, "run_queue", self.ran.append)
        self.patch.start()
        self.quiet = mock.patch.object(web_serve.Handler, "log_message", lambda *a: None)
        self.quiet.start()

    def tearDown(self):
        self.patch.stop()
        self.quiet.stop()
        self.srv.shutdown()
        self.srv.server_close()
        web_serve.Handler.lab_dir = None
        super().tearDown()

    def _req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=30)
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()

    def test_files_still_served(self):
        self.assertEqual(self._req("GET", "/index.html")[2], "hello")

    def test_lab_page(self):
        status, _, body = self._req("GET", "/lab.html")
        self.assertEqual(status, 200)
        self.assertIn("New replay", body)

    def test_post_queues_and_redirects(self):
        status, headers, _ = self._req("POST", "/lab/queue",
                                       urllib.parse.urlencode({"s_target_pe": "14"}))
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/lab.html")
        self.assertEqual(self.ran, [self.lab])
        self.assertEqual(len(ar.queued(self.lab)), 1)

    def test_bad_post_shows_errors_and_queues_nothing(self):
        status, _, body = self._req("POST", "/lab/queue",
                                    urllib.parse.urlencode({"s_target_pe": "400"}))
        self.assertEqual(status, 200)
        self.assertIn("Target P/E must be 6 to 25", body)
        self.assertEqual(ar.queued(self.lab), [])
        self.assertEqual(self.ran, [])

    def test_other_posts_and_big_bodies_refused(self):
        self.assertEqual(self._req("POST", "/index.html", "a=1")[0], 404)
        self.assertEqual(self._req("POST", "/lab/queue", "a=" + "x" * 5000)[0], 413)


if __name__ == "__main__":
    unittest.main()
