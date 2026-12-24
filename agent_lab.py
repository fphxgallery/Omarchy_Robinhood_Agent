#!/usr/bin/env python3
"""The lab page: live settings, the rule decisions, a form to queue a replay, every result.

web_serve runs this as a subprocess on each request, so a `git pull` shows up without a
restart and a bug here cannot take the file server down:

  python3 agent_lab.py page [--result ID] [--errors JSON]   # HTML on stdout
  python3 agent_lab.py enqueue < request.json                # {"id": ..., "errors": [...]}

Nothing here changes a live setting: the form can only queue a replay (agent_replay.py),
and a replay only reads snapshots.
"""
import argparse
import html
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent_gap  # noqa: E402
import agent_replay as ar  # noqa: E402
import web_theme  # noqa: E402

DECISIONS = "rule_decisions.json"
GAP_FILE = "gap.json"
LOG_ROWS = 60

CSS = """
.lab form{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 14px}
.lab label{display:flex;flex-direction:column;gap:3px;font-size:12px;color:var(--dim)}
.lab label.wide{grid-column:1/-1}
.lab input,.lab select{background:var(--card2);color:var(--ink);border:1px solid var(--line);
border-radius:8px;padding:6px 8px;font:inherit}
.lab input.chg,.lab select.chg{border-color:var(--accent)}
.lab .lt{display:flex;justify-content:space-between;gap:8px}
.lab .lt b{font-weight:400;color:var(--mid);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.lab .acts{grid-column:1/-1;display:flex;gap:10px;align-items:center}
.lab button{background:var(--accent-bg);color:var(--accent);
border:1px solid var(--accent);border-radius:8px;padding:7px 14px;font:inherit;cursor:pointer}
.lab button.ghost{background:transparent;color:var(--dim);border-color:var(--line)}
.lab .nchg{font-size:12px;color:var(--accent)}
.lab .err{background:var(--down-bg);color:var(--down);border-radius:8px;padding:8px 10px;margin-bottom:10px}
.lab table{width:100%;border-collapse:collapse;font-size:12px}
.lab td,.lab th{padding:5px 4px;border-top:1px solid var(--line);text-align:right;vertical-align:top}
.lab th{font-weight:400;color:var(--dim);border-top:0}
.lab td.l,.lab th.l{text-align:left}
.lab .note{color:var(--dim);font-size:11px;white-space:normal}
.lab .gap{margin-top:12px}
@media (max-width:700px){.lab .gap{overflow-x:auto}.lab .lt b{flex-shrink:0}}
.pill.better{background:var(--up-bg);color:var(--up)}.pill.worse{background:var(--down-bg);color:var(--down)}
.pill.noise{background:var(--soft);color:var(--mid)}.pill.blocked,.pill.failed{background:var(--warn-bg);color:var(--warn)}
.pill.queued{background:var(--accent-bg);color:var(--accent)}
"""


def _e(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def _read(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _pct(v, signed=True) -> str:
    if v is None:
        return "–"
    return ("%+.2f%%" if signed else "%.2f%%") % v


def _verdict_pill(v) -> str:
    cls = {"better": "better", "worse": "worse", "within noise": "noise"}.get(v, "noise")
    return '<span class="pill %s">%s</span>' % (cls, _e(v or "–"))


def form_card(live: dict, dates: list, errors: list) -> str:
    first, last = (dates[0], dates[-1]) if dates else ("", "")
    opts = []
    for kind, label in ar.FORMULA_LABELS.items():
        o = "".join('<option value="%s"%s>%s</option>'
                    % (k, " selected" if k == ar.LIVE_FORMULAS[kind] else "", _e(v))
                    for k, v in ar.FORMULAS[kind].items())
        live_name = ar.FORMULAS[kind][ar.LIVE_FORMULAS[kind]].replace(" (live)", "")
        opts.append('<label class="wide"><span class="lt">%s<b title="%s">live</b></span>'
                    '<select name="f_%s" data-live="%s" data-name="%s">%s</select></label>'
                    % (label, _e(live_name), kind, ar.LIVE_FORMULAS[kind], _e(live_name), o))
    nums = "".join(
        '<label><span class="lt">%s<b>live %s</b></span><input type="number" name="s_%s" '
        'value="%s" data-live="%s" min="%g" max="%g" step="%s"></label>'
        % (_e(lab), "%g" % live[n], n, "%g" % live[n], "%g" % live[n], lo, hi,
           "1" if integer else "any")
        for n, (_m, _c, lo, hi, integer, lab) in ar.SETTINGS.items())
    err = ('<div class="err">%s</div>' % "<br>".join(_e(x) for x in errors)) if errors else ""
    return """<div class="card"><h3>New replay<span>%(n)d snapshots · %(first)s → %(last)s</span></h3>
%(err)s<form method="post" action="/lab/queue">%(opts)s%(nums)s
<label>From<input type="date" name="from" value="%(first)s" min="%(first)s" max="%(last)s"></label>
<label>To<input type="date" name="to" value="%(last)s" min="%(first)s" max="%(last)s"></label>
<label class="wide">Label (optional)<input type="text" name="label" maxlength="120"></label>
<div class="acts"><button type="submit">Queue replay</button>
<button type="button" class="ghost" id="lab-reset">Reset to live</button>
<span class="nchg" id="lab-nchg" aria-live="polite" aria-atomic="true"></span></div></form>
<p class="note">Live values are read from the code; change them in a commit. Each replay runs
the live planner from an empty $%(cash)s book with only the changed values swapped in, next to
the live settings over the same dates. A difference of %(noise)g point or less is within noise.
Replays only read snapshots; nothing here changes a live setting.</p></div>
<script>(function(){var els=document.querySelectorAll('.lab [data-live]'),
n=document.getElementById('lab-nchg');
function f(el){el.classList.toggle('chg',String(el.value)!==el.dataset.live&&
!(el.type==='number'&&parseFloat(el.value)===parseFloat(el.dataset.live)));
var b=el.parentNode.querySelector('.lt b');if(b&&el.dataset.name)
b.textContent=el.classList.contains('chg')?'live: '+el.dataset.name:'live';}
function count(){var c=document.querySelectorAll('.lab .chg').length;
n.textContent=c?c+' changed':'';}
els.forEach(function(el){function g(){f(el);count();}
el.addEventListener('input',g);el.addEventListener('change',g);});
document.getElementById('lab-reset').addEventListener('click',function(){
els.forEach(function(el){el.value=el.dataset.live;f(el);});count();});})();</script>""" % {
        "n": len(dates), "first": first, "last": last, "err": err, "opts": "".join(opts),
        "nums": nums, "cash": "{:,.0f}".format(ar.START_CASH), "noise": ar.NOISE_PTS}


def _curve_svg(curve: list) -> str:
    if len(curve) < 2:
        return ""
    vals = [v for _, a, b in curve for v in (a, b)]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    w, h, n = 600.0, 160.0, len(curve) - 1

    def pts(i):
        return " ".join("%.1f,%.1f" % (j / n * w, h - (row[i] - lo) / span * (h - 10) - 5)
                        for j, row in enumerate(curve))
    return ('<div class="chart"><svg viewBox="0 0 600 160" preserveAspectRatio="none" '
            'role="img" aria-label="Book value, live settings and variant">'
            '<polyline points="%s" fill="none" stroke="var(--mid)" stroke-width="1.5"/>'
            '<polyline points="%s" fill="none" stroke="var(--accent)" stroke-width="2"/></svg>'
            '<div class="small muted"><span style="color:var(--mid)">— live settings</span> '
            '&nbsp; <span style="color:var(--accent)">— variant</span> &nbsp; %s → %s, '
            '$%s to $%s</div></div>'
            % (pts(1), pts(2), _e(curve[0][0]), _e(curve[-1][0]),
               "{:,.0f}".format(lo), "{:,.0f}".format(hi)))


def result_card(res: dict) -> str:
    if not res:
        return ('<div class="card"><h3>Result</h3><p class="muted">No replay has finished '
                'yet.</p></div>')
    req = res.get("request") or {}
    head = "%s · %s" % (_e(req.get("id")), "analyst" if req.get("source") == "analyst"
                        else "owner")
    if res.get("status") != "done":
        return ('<div class="card"><h3>Result<span>%s</span></h3><p><span class="pill failed">'
                'failed</span> %s</p></div>' % (head, _e(res.get("error"))))
    lv, vr = res.get("live") or {}, res.get("variant") or {}
    rows = ""
    for key, lab, signed in (("return_pct", "Return", True),
                             ("max_drawdown_pct", "Worst drawdown", True),
                             ("avg_cash_pct", "Average cash", False),
                             ("avg_slots_filled", "Average holdings", None),
                             ("buys", "Buys filled", None), ("sells", "Sells filled", None)):
        def f(v):
            if signed is None:
                return _e(v)
            return _pct(v, signed) if signed else "%.1f%%" % v if v is not None else "–"
        rows += '<tr><td class="l">%s</td><td>%s</td><td>%s</td></tr>' % (
            lab, f(lv.get(key)), f(vr.get(key)))
    names = "".join('<tr><td class="l">%s</td><td>%s</td><td>%s</td><td class="%s">%s</td></tr>'
                    % (_e(x["ticker"]), "{:+,.0f}".format(x["live"]),
                       "{:+,.0f}".format(x["variant"]), "pos" if x["diff"] > 0 else "neg",
                       "{:+,.0f}".format(x["diff"]))
                    for x in res.get("names") or [])
    q = ('<p class="note">Asked: %s</p>' % _e(req.get("question"))) if req.get("question") else ""
    label = ('<b>%s</b><br>' % _e(req.get("label"))) if req.get("label") else ""
    return """<div class="card"><h3>Result<span>%(head)s</span></h3>
<p>%(label)s%(change)s<br><span class="muted">%(frm)s → %(to)s, %(days)s snapshots</span></p>
<p>%(pill)s <b>%(diff)s points</b> vs the live settings</p>%(q)s
<table><tr><th class="l"></th><th>Live settings</th><th>Variant</th></tr>%(rows)s</table>
<div class="gap">%(svg)s</div>
%(names)s</div>""" % {
        "head": head, "label": label, "change": _e(res.get("change")),
        "frm": _e(lv.get("from")), "to": _e(lv.get("to")), "days": _e(lv.get("days")),
        "pill": _verdict_pill(res.get("verdict")),
        "diff": "%+.2f" % res["diff_pts"] if res.get("diff_pts") is not None else "–",
        "q": q, "rows": rows, "svg": _curve_svg(res.get("curve") or []),
        "names": ('<table class="gap"><tr><th class="l">Biggest differences, $</th>'
                  '<th>Live</th><th>Variant</th><th>Diff</th></tr>%s</table>' % names)
        if names else ""}


def log_card(log: list, waiting: list) -> str:
    rows = ""
    for q in waiting:
        rows += ('<tr><td class="l">%s</td><td class="l">%s</td><td class="l">%s</td>'
                 '<td colspan="3"></td><td><span class="pill queued">queued</span></td></tr>'
                 % (_e(q.get("asked")), _e(q.get("source")),
                    _e(q.get("label") or ar.describe(q, {}))))
    for e in list(reversed(log))[:LOG_ROWS]:
        st = e.get("status")
        if st == "done":
            what = '<a href="/lab.html?r=%s">%s</a>' % (_e(e.get("id")),
                                                       _e(e.get("label") or e.get("change")))
            verdict = _verdict_pill(e.get("verdict"))
        else:
            what = _e(e.get("label") or ar.describe(e, {}))
            verdict = '<span class="pill %s" title="%s">%s</span>' % (
                "blocked" if st == "blocked" else "failed",
                _e(e.get("reason") or e.get("error")), _e(st))
        rows += ('<tr><td class="l">%s</td><td class="l">%s</td><td class="l">%s%s</td>'
                 '<td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
                 % (_e(str(e.get("finished") or e.get("asked") or "")[:10]),
                    _e(e.get("source")), what,
                    ('<div class="note">%s</div>' % _e(e.get("reason")))
                    if st == "blocked" else "",
                    _pct(e.get("live_return_pct")), _pct(e.get("variant_return_pct")),
                    "%+.2f" % e["diff_pts"] if e.get("diff_pts") is not None else "–",
                    verdict))
    if not rows:
        rows = '<tr><td class="l muted" colspan="7">Nothing yet.</td></tr>'
    return ('<div class="card gap"><h3>Every replay<span>winners and losers, newest first'
            '</span></h3><table><tr><th class="l">Date</th><th class="l">By</th>'
            '<th class="l">Change</th><th>Live</th><th>Variant</th><th>Diff</th><th></th></tr>'
            '%s</table></div>' % rows)


def decisions_card(decisions: list) -> str:
    rows = ""
    for d in sorted(decisions or [], key=lambda d: str(d.get("decided_on") or d.get("date")),
                    reverse=True):
        st = str(d.get("status") or "")
        rows += ('<tr><td class="l">%s</td><td class="l"><span class="pill %s">%s</span></td>'
                 '<td class="l">%s<div class="note">%s</div></td><td>%s</td></tr>'
                 % (_e(d.get("decided_on") or d.get("date")), _e(st), _e(st),
                    _e(d.get("rule")), _e(d.get("note")), _e(d.get("retest") or "")))
    return ('<div class="card gap" id="rules"><h3>Rule decisions<span>the owner\'s record of '
            'the analyst\'s suggestions</span></h3><table><tr><th class="l">Decided</th>'
            '<th class="l"></th><th class="l">Rule</th><th>Retest</th></tr>%s</table></div>'
            % rows)


def render(lab_dir: str, result_id: str = None, errors: list = None) -> str:
    live = ar.live_settings()
    dates = ar.snapshot_dates(lab_dir=lab_dir)
    log = ar.read_log(lab_dir)
    waiting = ar.queued(lab_dir)
    res = None
    if result_id and all(c.isalnum() or c == "-" for c in result_id):
        res = _read(os.path.join(lab_dir, "results", result_id + ".json"))
    if res is None:
        done = [e for e in log if e.get("status") in ("done", "failed")]
        if done:
            res = _read(os.path.join(lab_dir, "results", done[-1]["id"] + ".json"))
    runs_dir = os.path.dirname(lab_dir.rstrip("/"))
    decisions = _read(os.path.join(runs_dir, DECISIONS)) or []
    # Where the gap to SPY and IWN came from: written by the daily run's report step
    # (agent_web), read here so the page does not rebuild it on every view.
    gap = agent_gap.card_html(_read(os.path.join(runs_dir, GAP_FILE)) or {})
    body = ('<style>%s</style><div class="lab"><div class="grid-main"><div class="stack">%s'
            '</div><div class="stack">%s</div></div>%s%s%s</div>'
            % (CSS, form_card(live, dates, errors or []), result_card(res), gap,
               log_card(log, waiting), decisions_card(decisions)))
    if waiting:
        body += '<script>setTimeout(function(){location.reload();},5000);</script>'
    return web_theme.page("Lab", "lab", body, crumb="Lab", refresh=False,
                          context="%d waiting" % len(waiting) if waiting else "")


def form_to_request(fields: dict) -> dict:
    """The posted form, as a request. Field names only; agent_replay.validate checks values."""
    req = {"settings": {}, "formulas": {}}
    for k, v in fields.items():
        if k.startswith("s_") and v != "":
            req["settings"][k[2:]] = v
        elif k.startswith("f_"):
            req["formulas"][k[2:]] = v
        elif k in ("from", "to", "label") and v != "":
            req[k] = v
    req["source"] = "owner"
    return req


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Render the lab page or queue a replay.")
    ap.add_argument("cmd", choices=("page", "enqueue"))
    ap.add_argument("--lab-dir", default=ar.LAB_DIR)
    ap.add_argument("--result")
    ap.add_argument("--errors", help="JSON list of form errors to show")
    a = ap.parse_args(argv)
    if a.cmd == "page":
        sys.stdout.write(render(a.lab_dir, a.result, json.loads(a.errors) if a.errors else []))
        return 0
    try:
        fields = json.load(sys.stdin)
        req = form_to_request(fields if isinstance(fields, dict) else {})
        rid, errors = ar.enqueue(req, a.lab_dir)
    except OSError as e:
        rid, errors = None, ["the lab directory is not writable (%s)" % e.strerror]
    except ValueError:
        rid, errors = None, ["bad request"]
    print(json.dumps({"id": rid, "errors": errors}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
