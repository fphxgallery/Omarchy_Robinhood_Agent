#!/usr/bin/env python3
"""Presentation helpers shared by the runner and the dashboard.

WHY A SEPARATE MODULE. Two things print the same facts -- the daily run as it happens, the
dashboard between runs -- and they should not disagree about what a stale snapshot looks
like or which colour means "refused". Keeping the vocabulary in one place is also what
makes it testable: colour and glyph choice are decisions, and decisions deserve tests.

TWO THINGS DEGRADE RATHER THAN BREAK.

  COLOUR is emitted only to a terminal. Piped into a file, a pager, or the systemd journal
  -- which is where the scheduled run's output goes -- it is dropped, because a log full of
  escape sequences is worse than a plain one. NO_COLOR is honoured.

  GLYPHS fall back to ASCII when the output encoding is not UTF-8. AgentOS runs under the C
  locale, foot falls back to C.UTF-8 for its own display, and a systemd unit inherits
  neither, so a box-drawing character is a real UnicodeEncodeError waiting for the one run
  nobody is watching. The fallback is not cosmetic: a crash in the status line would take
  the run with it.
"""

import os
import sys

RESET = "\033[0m"
_CODES = {"dim": "\033[2m", "bold": "\033[1m", "red": "\033[31m", "green": "\033[32m",
          "yellow": "\033[33m", "blue": "\033[34m", "cyan": "\033[36m",
          "grey": "\033[90m"}

UNICODE_GLYPHS = {"tl": "┌", "tr": "┐", "bl": "└", "br": "┘",
                  "h": "─", "v": "│", "ok": "✓", "bad": "✗",
                  "warn": "!", "dot": "•", "arrow": "→"}
ASCII_GLYPHS = {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|",
                "ok": "OK", "bad": "X", "warn": "!", "dot": "*", "arrow": "->"}


def supports_colour(stream=None) -> bool:
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return bool(getattr(stream, "isatty", lambda: False)())


def supports_unicode(stream=None) -> bool:
    enc = getattr(stream or sys.stdout, "encoding", None) or ""
    return "utf" in enc.lower()


class Style:
    """Colour and glyphs for one output stream, decided once."""

    def __init__(self, stream=None, colour=None, unicode_=None):
        self.stream = stream or sys.stdout
        self.colour = supports_colour(self.stream) if colour is None else colour
        self.g = (UNICODE_GLYPHS if (supports_unicode(self.stream)
                                     if unicode_ is None else unicode_)
                  else ASCII_GLYPHS)

    def __call__(self, text, *names) -> str:
        if not self.colour or not names:
            return text
        return "".join(_CODES[n] for n in names if n in _CODES) + text + RESET

    def rule(self, width: int = 48) -> str:
        return self(self.g["h"] * width, "grey")

    def header(self, text: str, width: int = 48) -> str:
        pad = max(0, width - len(text) - 3)
        return self("%s %s %s" % (self.g["h"], text, self.g["h"] * pad), "bold", "cyan")

    def verdict(self, ok: bool, text: str) -> str:
        glyph = self.g["ok"] if ok else self.g["bad"]
        return self("%s %s" % (glyph, text), "green" if ok else "red")


def human_duration(seconds: float) -> str:
    """'4h 12m', '3m 09s', '42s', 'now'. Coarse on purpose above an hour."""
    s = int(round(seconds))
    if s <= 0:
        return "now"
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm %02ds" % (s // 60, s % 60)
    if s < 86400:
        return "%dh %02dm" % (s // 3600, (s % 3600) // 60)
    return "%dd %02dh" % (s // 86400, (s % 86400) // 3600)


def human_age(seconds: float) -> str:
    return "just now" if seconds < 60 else human_duration(seconds) + " ago"


def bar(pct: float, width: int = 12, style: Style = None) -> str:
    """A proportion as a bar. Clamped, because a negative or >100 value is a bug upstream
    and a bar that wraps the line hides it."""
    st = style or Style()
    filled = max(0, min(width, int(round(width * pct / 100.0))))
    full, empty = ("#", ".") if st.g is ASCII_GLYPHS else ("█", "░")
    return full * filled + empty * (width - filled)
