#!/usr/bin/env python3
"""The report's file server: Python's own, plus one header.

`python3 -m http.server` sends Last-Modified and no Cache-Control, so a browser is free to
reuse a page it fetched earlier without asking -- and on 2026-10-10 the analyst page, which
does not auto-refresh, kept showing the old sidebar after the files were rewritten. With
"Cache-Control: no-cache" the browser still keeps its copy but asks first, and gets a cheap
304 when nothing changed. Read-only, one directory, nothing else.
"""
import argparse
import functools
import http.server


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", required=True)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args(argv)
    handler = functools.partial(Handler, directory=a.dir)
    http.server.ThreadingHTTPServer((a.bind, a.port), handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
