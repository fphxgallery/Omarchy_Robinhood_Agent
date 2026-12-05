#!/usr/bin/env python3
"""The report's file server: Python's own, plus one header and the lab.

`python3 -m http.server` sends Last-Modified and no Cache-Control, so a browser is free to
reuse a page it fetched earlier without asking -- and on 2026-10-10 the analyst page, which
does not auto-refresh, kept showing the old sidebar after the files were rewritten. With
"Cache-Control: no-cache" the browser still keeps its copy but asks first, and gets a cheap
304 when nothing changed.

The lab (2026-12-04) is the one thing that is not a file. GET /lab.html renders the page
and POST /lab/queue queues a replay; both run agent_lab.py as a subprocess, so a git pull
shows up without a restart. A queued replay runs in a background thread through
agent_replay.py --run-queue. The only thing a POST can do is add a validated request to
~/stock_agent_runs/lab/queue (at most a few waiting); a replay reads snapshots and writes
its result under the lab directory. No live setting, order or broker call is reachable
from here. Everything else stays read-only.
"""
import argparse
import functools
import http.server
import json
import os
import subprocess
import sys
import threading
import urllib.parse

REPO = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 4096
_runner = threading.Lock()


def _lab(args: list, stdin: str = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, os.path.join(REPO, "agent_lab.py")] + args,
                          input=stdin, capture_output=True, text=True, timeout=timeout,
                          cwd=REPO)


def run_queue(lab_dir: str) -> None:
    """Run the queue in the background. One thread at a time here; agent_replay's own lock
    keeps it from racing the daily run."""
    def work():
        if not _runner.acquire(blocking=False):
            return
        try:
            subprocess.run([sys.executable, os.path.join(REPO, "agent_replay.py"),
                            "--run-queue", "--lab-dir", lab_dir],
                           capture_output=True, timeout=3600, cwd=REPO)
        except Exception as e:              # noqa: BLE001 -- the server must stay up
            print("lab runner: %s" % e, file=sys.stderr)
        finally:
            _runner.release()
    threading.Thread(target=work, daemon=True).start()


class Handler(http.server.SimpleHTTPRequestHandler):
    lab_dir = None

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def _send_html(self, text: str, code: int = 200):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _lab_page(self, result: str = None, errors: list = None):
        args = ["page", "--lab-dir", self.lab_dir]
        if result:
            args += ["--result", result]
        if errors:
            args += ["--errors", json.dumps(errors)]
        try:
            p = _lab(args)
            if p.returncode == 0:
                return self._send_html(p.stdout)
            err = p.stderr.strip().splitlines()[-1:] or ["unknown error"]
        except subprocess.TimeoutExpired:
            err = ["timed out"]
        self._send_html("<pre>lab page failed: %s</pre>"
                        % err[0].replace("&", "&amp;").replace("<", "&lt;"), 500)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if self.lab_dir and url.path in ("/lab.html", "/lab"):
            q = urllib.parse.parse_qs(url.query)
            return self._lab_page((q.get("r") or [None])[0])
        return super().do_GET()

    def do_HEAD(self):
        if self.lab_dir and urllib.parse.urlsplit(self.path).path in ("/lab.html", "/lab"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            return self.end_headers()
        return super().do_HEAD()

    def do_POST(self):
        if not self.lab_dir or urllib.parse.urlsplit(self.path).path != "/lab/queue":
            return self.send_error(404)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            return self.send_error(413)
        raw = self.rfile.read(n).decode("utf-8", "replace")
        fields = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        try:
            p = _lab(["enqueue", "--lab-dir", self.lab_dir], stdin=json.dumps(fields))
            out = json.loads(p.stdout or "{}")
        except (subprocess.TimeoutExpired, ValueError):
            out = {"id": None, "errors": ["the lab could not queue that"]}
        if out.get("id"):
            run_queue(self.lab_dir)
            self.send_response(303)
            self.send_header("Location", "/lab.html")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        return self._lab_page(errors=out.get("errors") or ["the lab could not queue that"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", required=True)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--lab-dir", help="enable the lab page; the unit must allow writes here")
    a = ap.parse_args(argv)
    Handler.lab_dir = os.path.abspath(os.path.expanduser(a.lab_dir)) if a.lab_dir else None
    if Handler.lab_dir:
        run_queue(Handler.lab_dir)          # pick up anything left from before a restart
    handler = functools.partial(Handler, directory=a.dir)
    http.server.ThreadingHTTPServer((a.bind, a.port), handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
