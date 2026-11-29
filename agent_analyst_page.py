#!/usr/bin/env python3
"""The analyst's own pages: one per day's note, under web/analyst/.

The main report shows the analyst's headline and watch list, with the observations folded;
the full note -- observations, watch list, questions, and rule suggestions with their
status -- lives here, one page per date, linked forward and back.

SUGGESTION STATUS is the owner's call, recorded in runs/rule_decisions.json when they say
so in chat (decided 2026-10-07): a list of {"date", "rule", "status", "decided_on", "note"}
where status is "adopted", "declined" or "tested" (decided 2026-10-09: replayed, kept open,
with the result and a "retest" date in the note). A suggestion with no record is "open". It is
matched by the note's date and the suggestion's rule name, so the same rule suggested
again on a later day is a new, open suggestion.

Static pages in the shared web_theme shell: the same inline style and script as the main
page, nothing loaded from outside.
"""

import datetime
import glob
import html
import json
import os
import re

DECISIONS = "rule_decisions.json"

# ---- observations as text (2026-11-11) -----------------------------------------------------
# The analyst writes each observation as markdown: a bold first line for its title, then "- "
# bullets, two-space-indented sub-bullets and **bold** lead-ins. The page renders that much
# markdown and no more: tickers that have a stock page become links, and signed figures
# (+$7, -2.92%, −11.2%) are coloured. Prose is sans-serif; tickers and figures stay mono.
OBS_STYLE = """<style>
.obs{padding:14px 0;border-top:1px solid var(--line)}.obs:first-of-type{border-top:0;padding-top:4px}
.obs .hd{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.obs .ttl,.prose{font-family:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",sans-serif}
.obs .ttl{font-weight:600;font-size:14.5px;line-height:1.35;color:var(--ink)}
.prose{font-size:13.5px;line-height:1.6;color:var(--mid)}.prose b{color:var(--ink);font-weight:600}
.prose ul{margin:0;padding-left:18px}.prose ul ul{padding-left:16px;margin:2px 0 4px}
.prose li{margin:3px 0}.prose li::marker{color:var(--dim)}.prose ul ul li{color:var(--dim)}
.prose ul ul li::marker{color:var(--line)}.prose p{margin:4px 0}
.prose a.t,.prose .n{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,monospace;font-size:12.5px}
.prose a.t{font-weight:600;color:var(--ink);text-decoration:none;border-bottom:1px dotted var(--dim)}
.prose a.t:hover{color:var(--accent);border-color:var(--accent)}
.prose .n{white-space:nowrap}.prose .n.pos{color:var(--up)}.prose .n.neg{color:var(--down)}
</style>"""
_SIGNED = re.compile(r"(?<![\w.$/])([+\-\u2212]\$?\d[\d,]*(?:\.\d+)?%?)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITEM = re.compile(r"( *)- (.*)")



# Question kinds (2026-11-25): bugs first, so a busy owner answers those and can leave the
# news ones. Notes before then hold plain strings and show untagged.
_Q_PILL = {"possible bug": "down", "outside fact": "accent", "your call": "warn"}
_Q_ORDER = {"possible bug": 0, "outside fact": 1, "your call": 2}


def _question(q):
    """(kind or None, text) from a tagged question or an older plain string."""
    if isinstance(q, dict):
        k = q.get("kind")
        return (k if k in _Q_PILL else None), q.get("text") or ""
    return None, str(q)

def _ticker_re(tickers):
    ts = sorted({t for t in tickers if t and re.fullmatch(r"[A-Z][A-Z0-9.]{0,5}", t)},
                key=len, reverse=True)
    return re.compile(r"(?<![\w.])(%s)(?![\w])" % "|".join(map(re.escape, ts))) if ts else None


def inline(text: str, tk=None) -> str:
    """One line: escaped, **bold**, signed figures coloured, tickers linked."""
    s = _e(text)
    s = _BOLD.sub(r"<b>\1</b>", s)
    s = _SIGNED.sub(lambda m: '<span class="n %s">%s</span>' % (
        "neg" if m.group(1)[0] in "-\u2212" else "pos", m.group(1)), s)
    if tk:
        # Only outside tags, so a ticker inside an attribute is never touched.
        s = re.sub(r"(<[^>]*>)|([^<]+)", lambda m: m.group(1) or tk.sub(
            r'<a class="t" href="../stock/\1.html">\1</a>', m.group(2)), s)
    return s


def observation_html(text: str, tk=None) -> tuple:
    """(title, body html) for one observation's markdown."""
    lines = (text or "").split("\n")
    title = ""
    if lines and re.fullmatch(r"\*\*[^*]+\*\*", lines[0].strip()):
        title, lines = lines[0].strip()[2:-2], lines[1:]
    out, depth = [], 0
    for ln in lines:
        if not ln.strip():
            continue
        m = _ITEM.match(ln)
        if not m:
            out.append("</li></ul>" * depth)
            depth = 0
            out.append("<p>%s</p>" % inline(ln.strip(), tk))
            continue
        d = min(len(m.group(1)) // 2 + 1, depth + 1)
        if d > depth:
            out.append("<ul><li>")
        else:
            out.append("</li></ul>" * (depth - d) + "</li><li>")
        depth = d
        out.append(inline(m.group(2), tk))
    out.append("</li></ul>" * depth)
    return inline(title, tk), "".join(out)


def stock_pages(web_dir: str) -> set:
    """Tickers with a page under web/stock/ (written before these pages)."""
    return {os.path.basename(p)[:-5] for p in glob.glob(os.path.join(web_dir, "stock", "*.html"))
            if "-" not in os.path.basename(p)}


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _day(iso: str) -> str:
    try:
        return datetime.date.fromisoformat(iso).strftime("%a %b %-d, %Y")
    except (TypeError, ValueError):
        return str(iso)


def _short(iso: str) -> str:
    try:
        return datetime.date.fromisoformat(iso).strftime("%b %-d")
    except (TypeError, ValueError):
        return str(iso)


def load_notes(runs_dir: str) -> list:
    """Every saved note, oldest first."""
    out = []
    for p in sorted(glob.glob(os.path.join(runs_dir, "20*", "analyst_20*.json"))):
        try:
            with open(p) as fh:
                n = json.load(fh)
        except (OSError, ValueError):
            continue
        if n.get("date") and n.get("headline"):
            out.append(n)
    return sorted(out, key=lambda n: n["date"])


def load_decisions(runs_dir: str) -> list:
    try:
        with open(os.path.join(runs_dir, DECISIONS)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def status(decisions: list, date: str, rule: str) -> dict:
    for d in decisions:
        if d.get("date") == date and d.get("rule") == rule:
            return d
    return {"status": "open"}


def page_name(date: str) -> str:
    return "%s.html" % date


ARCHIVE_SHOWN = 10          # the note page's card; every note is on all.html (2026-10-29)
ALL_NOTES = "all.html"


def _archive_row(a: dict) -> str:
    return ('<div class="row">%s<a href="%s">%s</a> · %s</div>'
            % ('<span class="pill weekly">weekly</span> ' if a.get("kind") == "weekly" else "",
               page_name(a["date"]), _e(_short(a["date"])), _e(a["headline"])))


def render_note(note: dict, decisions: list, prev: str = None, nxt: str = None,
                archive: list = (), report_href: str = "../index.html",
                tickers=()) -> str:
    d = note["date"]
    tk = _ticker_re(tickers)
    blocks = []
    for o in note.get("observations") or []:
        title, body = observation_html(o.get("text", ""), tk)
        blocks.append('<div class="obs"><div class="hd"><span class="k">%s</span>'
                      '<span class="ttl">%s</span></div><div class="prose">%s</div></div>'
                      % (_e(o.get("kind", "")), title, body))
    obs = OBS_STYLE + "".join(blocks) if blocks else '<p class="muted">None.</p>'
    sugg = []
    for s in note.get("rule_suggestions") or []:
        st = status(decisions, d, s.get("rule", ""))
        label = {"adopted": "Adopted %s" % _short(st.get("decided_on", "")),
                 "tested": "Tested %s%s" % (_short(st.get("decided_on", "")),
                                            " · retest %s" % _short(st["retest"])
                                            if st.get("retest") else ""),
                 "declined": "Declined %s" % _short(st.get("decided_on", ""))}.get(
            st["status"], "Open")
        sugg.append(
            '<div class="row"><div class="sug-head"><b>%s</b><span class="pill %s">%s</span>'
            '</div><div>%s</div><div class="muted small">Evidence: %s<br>Test: %s<br>%s '
            'confidence%s</div></div>'
            % (_e(s.get("rule", "")), _e(st["status"]), _e(label), _e(s.get("change", "")),
               _e(s.get("evidence", "")), _e(s.get("test", "")), _e(s.get("confidence", "")),
               (" · " + _e(st["note"])) if st.get("note") else ""))
    watch = "".join('<tr><td style="width:56px"><b>%s</b></td><td>%s</td></tr>'
                    % (_e(w["ticker"]), _e(w["why"]))
                    for w in note.get("watch") or [])
    qs = "".join('<div class="row">%s%s</div>'
                 % ('<span class="pill %s">%s</span> ' % (_Q_PILL[k], _e(k)) if k else "",
                    _e(t))
                 for k, t in sorted((_question(q) for q in note.get("questions") or []),
                                    key=lambda kt: _Q_ORDER.get(kt[0], 3)))
    arch = "".join(_archive_row(a) for a in sorted(archive, key=lambda a: a["date"],
                                                    reverse=True)[:ARCHIVE_SHOWN])
    if len(archive) > ARCHIVE_SHOWN:
        arch += '<div class="row"><a href="%s">All %d notes →</a></div>' % (ALL_NOTES,
                                                                          len(archive))
    import web_theme
    body = """
<div class="nav small" style="display:flex;justify-content:space-between;margin-bottom:6px">
<a href="%(report)s">← Report</a><span class="muted">%(prev)s · %(day)s · %(next)s</span></div>
<div class="card" style="margin:6px 0 14px">
<h1 style="font-size:20px;line-height:1.4;margin:0">%(headline)s</h1></div>
<div class="grid-main"><div class="stack">
<div class="card"><h3>Observations<span>%(n_obs)d</span></h3>%(obs)s</div>
</div><div class="stack">
<div class="card"><h3>Watch<span>%(n_watch)d</span></h3><table class="list">%(watch)s</table></div>
<div class="card"><h3>Questions for you<span>ask in chat</span></h3>%(qs)s</div>
<div class="card"><h3>Earlier notes<span>%(n_arch)s</span></h3>%(arch)s</div>
<div class="card"><h3>Rule suggestions<span>%(n_sugg)d · status set in chat</span></h3>%(sugg)s</div>
</div></div>
""" % {
        "report": report_href, "day": _e(_day(d)),
        "prev": ('<a href="%s">‹ %s</a>' % (page_name(prev), _e(_short(prev)))) if prev
        else "‹",
        "next": ('<a href="%s">%s ›</a>' % (page_name(nxt), _e(_short(nxt)))) if nxt else "›",
        "kind": "weekly review" if note.get("kind") == "weekly" else "daily note",
        "model": _e(note.get("model", "")), "headline": _e(note.get("headline", "")),
        "obs": obs, "n_obs": len(note.get("observations") or []),
        "sugg": "".join(sugg) or '<p class="muted">None today.</p>',
        "n_sugg": len(note.get("rule_suggestions") or []),
        "watch": watch or '<tr><td class="muted">Nothing flagged.</td></tr>',
        "n_watch": len(note.get("watch") or []),
        "qs": qs or '<p class="muted">None.</p>',
        "arch": arch, "n_arch": ("%d of %d" % (ARCHIVE_SHOWN, len(archive))
                                 if len(archive) > ARCHIVE_SHOWN else str(len(archive))),
    }
    return web_theme.page("RH Agent · analyst %s" % d, "analyst", body, base="../",
                          crumb="Analyst", context=_day(d),
                          refresh=False)


def render_all(notes: list, report_href: str = "../index.html") -> str:
    """Every note, newest first, one card per month."""
    import web_theme
    months = {}
    for n in sorted(notes, key=lambda n: n["date"], reverse=True):
        months.setdefault(n["date"][:7], []).append(n)
    cards = "".join(
        '<div class="card" style="margin-bottom:12px"><h3>%s<span>%d</span></h3>%s</div>'
        % (_e(datetime.date.fromisoformat(m + "-01").strftime("%B %Y")), len(ns),
           "".join(_archive_row(n) for n in ns))
        for m, ns in months.items())
    body = ('<div class="nav small" style="margin-bottom:6px"><a href="%s">← Report</a></div>'
            '<h1 style="font-size:22px;margin:6px 0 14px">All analyst notes</h1>%s'
            % (report_href, cards or '<p class="muted">No notes yet.</p>'))
    return web_theme.page("RH Agent · analyst notes", "analyst", body, base="../",
                          crumb="Analyst", context="all notes",
                          refresh=False)


def write_pages(runs_dir: str, web_dir: str) -> list:
    """(Re)write every note's page; the set is small, and statuses change after the fact."""
    notes = load_notes(runs_dir)
    decisions = load_decisions(runs_dir)
    tickers = stock_pages(web_dir)
    out_dir = os.path.join(web_dir, "analyst")
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for i, n in enumerate(notes):
        page = render_note(n, decisions, notes[i - 1]["date"] if i else None,
                           notes[i + 1]["date"] if i + 1 < len(notes) else None, notes,
                           tickers=tickers)
        path = os.path.join(out_dir, page_name(n["date"]))
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(page)
        os.replace(tmp, path)
        written.append(path)
    path = os.path.join(out_dir, ALL_NOTES)
    with open(path + ".tmp", "w") as fh:
        fh.write(render_all(notes))
    os.replace(path + ".tmp", path)
    if notes:
        # The sidebar's Analyst link: always the newest note.
        latest = os.path.join(out_dir, "latest.html")
        with open(written[-1]) as src, open(latest + ".tmp", "w") as dst:
            dst.write(src.read())
        os.replace(latest + ".tmp", latest)
    return written
