#!/usr/bin/env python3
"""One page per stock: web/stock/<TICKER>.html, the name's whole story in one place.

Built 2026-11-11 so "what happened to X?" is answered by a page instead of a search through
plans and logs. Everything comes from files the run already writes; nothing is fetched:

  * plan_<day>.json      price, fair value, buy-below, exit, shares and P&L per day; the
                         orders planned for the name and the notes that mention it
  * briefing_<day>.json  the snapshot figures the gates read (P/E, forward P/E, ROE, debt,
                         margin) and the screen rank, from 2026-10-20 on
  * analyst_<day>.json   the analyst's watch-list lines about the name
  * fills_ledger.json    what actually filled, and who placed it
  * news.json            the name's headlines (snapshot dir), from the news step

Layout A (2026-11-12): a header with the ticker, its badges and the position; the chart and
the activity (repeats folded) on the left; valuation, the gates with a trend arrow and
sparkline each, and the news on the right.

A page is written for every name held or pending now, and every name traded in the last
PAGE_DAYS days. Report-only: no rule reads any of it.
"""

import datetime
import glob
import html
import json
import os
import re

import agent_value as av

PAGE_DAYS = 120
GATE_ROWS = 10                 # rows on the stock page; the rest on <T>-figures.html
TIMELINE_ROWS = 10             # rows the stock page always shows; the rest on <T>-timeline.html
# The page carries up to this many activity rows, and a script shows as many as fit beside
# the right column (never fewer than TIMELINE_ROWS), so the card fills without empty space.
TIMELINE_FIT_MAX = 60
TIMELINE_FIT_MIN = 5            # the fit never shows fewer, however short the right column
# The same every day for a name that is fully sized or can't afford a share: left out of the
# timeline, as the dashboard folds them into one line (agent_web.today_notes).
ROUTINE = (re.compile(r"^(\w+): actionable, but [\d.]+ of room buys no whole share"),
           re.compile(r"^(\w+): top-up of \d+ sh \([\d.]+\) is under"),
           re.compile(r"^(\w+): an open buy order already reserves"),
           re.compile(r"^(\w+): [\d.]+ of slot room unused, but the price"))


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def _read(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _days(runs_dir: str) -> list:
    return sorted(os.path.basename(p) for p in glob.glob(os.path.join(runs_dir, "20??-??-??"))
                  if os.path.isdir(p))


def _money(v) -> str:
    return "$%.2f" % v if isinstance(v, (int, float)) else "—"


def _f(v, fmt="%.2f"):
    return fmt % v if isinstance(v, (int, float)) else "—"


def collect(runs_dir: str) -> dict:
    """{ticker: {"series", "figures", "events", "info"}} over every run day on disk."""
    out = {}

    def rec(t):
        return out.setdefault(t, {"series": [], "figures": [], "events": [], "info": {}})

    for day in _days(runs_dir):
        d = os.path.join(runs_dir, day)
        plan = _read(os.path.join(d, "plan_%s.json" % day)) or {}
        # Plans before 2026-11-11 carry no exit_price; the day's pre-trade orders do.
        exits = {}
        try:
            for t, lst in av.open_orders_from(
                    _read(os.path.join(d, "orders_%s.json" % day)) or {}).items():
                sells = [o for o in lst if o["side"] == "sell" and o.get("price")]
                if len(sells) == 1:
                    exits[t] = sells[0]["price"]
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        for b in plan.get("positions") or []:
            r = rec(b["ticker"])
            r["series"].append({"date": day, **{k: b.get(k) for k in (
                "price", "fair", "buy_below", "exit_price", "shares", "avg_price", "pnl_pct")}})
            if r["series"][-1]["exit_price"] is None:
                r["series"][-1]["exit_price"] = exits.get(b["ticker"])
            r["info"].update({k: b[k] for k in ("sector", "industry") if b.get(k)})
        for i in plan.get("items") or []:
            if i.get("ticker"):
                rec(i["ticker"])["events"].append(
                    (day, "order", "%s%s" % (
                        {"place_buy": "Buy %g @ %.2f" % (i.get("shares") or 0,
                                                         i.get("limit_price") or 0),
                         "place_sell": "Sell %g @ %.2f" % (i.get("shares") or 0,
                                                           i.get("limit_price") or 0),
                         "cancel": "Cancel order"}.get(i["action"], i["action"]),
                        " — " + i["rule"] if i.get("rule") else "")))
        for n in plan.get("notes") or []:
            m = re.match(r"^([A-Z][A-Z0-9.]{0,6}): ", n)
            if m and not any(rx.match(n) for rx in ROUTINE):
                rec(m.group(1))["events"].append((day, "note", n[len(m.group(0)):]))
        brief = _read(os.path.join(d, "briefing_%s.json" % day)) or {}
        seen = set()
        for kind in ("holdings", "pending_buys", "candidates"):
            for h in brief.get(kind) or []:
                t = h.get("ticker")
                if not t or t in seen:
                    continue
                seen.add(t)
                snap = h.get("snapshot") or h
                rec(t)["figures"].append({
                    "date": day, "pe": snap.get("pe"), "forward_pe": snap.get("forward_pe"),
                    "roe_pct": snap.get("roe_pct"), "debt_eq": snap.get("debt_eq"),
                    "profit_margin_pct": snap.get("profit_margin_pct"),
                    "status": h.get("screen_status") or (
                        "rank #%s" % h["rank_position"] if h.get("rank_position") else ""),
                    "broken": h.get("broken_gates_today") or []})
                info = rec(t)["info"]
                for k in ("sector", "industry", "country", "company"):
                    v = h.get(k) or snap.get(k)
                    if v:
                        info[k] = v
                if snap.get("earnings_date"):
                    info["earnings_date"] = snap["earnings_date"]
        note = _read(os.path.join(d, "analyst_%s.json" % day)) or {}
        for w in note.get("watch") or []:
            if w.get("ticker"):
                rec(w["ticker"])["events"].append((day, "analyst", w.get("why", "")))

    ledger = _read(os.path.join(runs_dir, "fills_ledger.json")) or {}
    for o in (ledger.values() if isinstance(ledger, dict) else ledger):
        try:
            qty = float(o.get("cumulative_quantity") or 0)
        except (TypeError, ValueError):
            continue
        if not o.get("symbol") or qty <= 0:
            continue
        when = (o.get("last_transaction_at") or o.get("created_at") or "")[:10]
        rec(o["symbol"])["events"].append(
            (when, "fill", "%s %g @ %s%s" % ("Bought" if o.get("side") == "buy" else "Sold", qty,
                                            _f(float(o.get("average_price") or 0)),
                                            " (placed by you)" if o.get("placed_agent") == "user"
                                            else "")))
    return out


def pages_for(data: dict, plan: dict, today: str) -> list:
    """Tickers that get a page: held, pending, or traded in the last PAGE_DAYS days."""
    cut = (datetime.date.fromisoformat(today) - datetime.timedelta(days=PAGE_DAYS)).isoformat()
    keep = {b["ticker"] for b in plan.get("positions") or []}
    keep |= {o["ticker"] for o in plan.get("open_buys") or []}
    for t, r in data.items():
        if any(k == "fill" and d >= cut for d, k, _ in r["events"]):
            keep.add(t)
    return sorted(t for t in keep if t in data)


def chart_svg(series: list, fills: list) -> str:
    """Price with fair value, buy-below and the exit over the plan days; fills as dots."""
    pts = [s for s in series if s.get("price")]
    if len(pts) < 2:
        return '<p class="muted small">Not enough days held to draw.</p>'
    W, H, L, R, T, B = 760, 220, 46, 10, 10, 22
    vals = [s[k] for s in pts for k in ("price", "fair", "buy_below", "exit_price")
            if isinstance(s.get(k), (int, float))]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.06 or 1.0
    lo, hi = lo - pad, hi + pad
    n = len(pts)

    def x(i):
        return L + (W - L - R) * i / (n - 1)

    def y(v):
        return T + (H - T - B) * (1 - (v - lo) / (hi - lo))

    def line(key, cls):
        segs, cur = [], []
        for i, s in enumerate(pts):
            v = s.get(key)
            if isinstance(v, (int, float)):
                cur.append("%.1f,%.1f" % (x(i), y(v)))
            elif cur:
                segs.append(cur)
                cur = []
        if cur:
            segs.append(cur)
        return "".join('<polyline class="%s" points="%s"/>' % (cls, " ".join(c))
                       for c in segs if len(c) > 1)

    idx = {s["date"]: i for i, s in enumerate(pts)}
    dots = []
    for day, side, price in fills:
        i = idx.get(day)
        if i is None or price is None:
            continue
        dots.append('<circle class="f-%s" cx="%.1f" cy="%.1f" r="4"><title>%s %s @ %.2f</title>'
                    '</circle>' % (side, x(i), y(price), day, side, price))
    ticks = "".join('<text x="%d" y="%.1f" class="ax">%.2f</text>' % (L - 6, y(v) + 3, v)
                    for v in (lo + pad, (lo + hi) / 2, hi - pad))
    dates = "".join('<text x="%.1f" y="%d" class="ax" text-anchor="middle">%s</text>'
                    % (x(i), H - 6, pts[i]["date"][5:]) for i in sorted({0, n // 2, n - 1}))
    return ('<svg viewBox="0 0 %d %d" class="schart" role="img" aria-label="price history">'
            '<style>.schart polyline{fill:none;stroke-width:1.6}.schart .p{stroke:var(--accent);'
            'stroke-width:2}.schart .fv{stroke:var(--up)}.schart .bb{stroke:var(--up);'
            'stroke-dasharray:4 3;opacity:.7}.schart .ex{stroke:var(--warn);stroke-width:2.6;stroke-dasharray:6 4}'
            '.schart .ax{font-size:10px;fill:var(--dim);text-anchor:end}.schart .f-buy{fill:'
            'var(--up)}.schart .f-sell{fill:var(--down)}</style>%s%s%s%s%s%s%s</svg>'
            '<div class="muted small"><span style="color:var(--accent)">━</span> price · '
            '<span style="color:var(--up)">━</span> fair value · <span style="color:var(--up)">'
            '┅</span> buy-below · <span style="color:var(--warn)">┅</span> exit · dots: fills'
            '</div>'
            % (W, H, ticks, dates, line("fair", "fv"), line("buy_below", "bb"),
               line("exit_price", "ex"), line("price", "p"), "".join(dots)))


def render(t: str, r: dict, plan: dict, base: str = "../", news: list = ()) -> str:
    """The stock page (layout A, 2026-11-12): a header, then the chart and activity on the
    left; valuation, gates with their trend, and news on the right."""
    import web_theme
    pos = next((b for b in plan.get("positions") or [] if b["ticker"] == t), None)
    fills = []
    for day, kind, text in r["events"]:
        if kind == "fill":
            m = re.match(r"(Bought|Sold) [\d.]+ @ ([\d.]+)", text)
            if m:
                fills.append((day, "buy" if m.group(1) == "Bought" else "sell",
                              float(m.group(2))))
    left = ('<div class="card"><h3>Price, fair value and exit<span>daily runs</span></h3>%s</div>'
            % chart_svg(r["series"], fills)) + timeline_card(t, r, TIMELINE_ROWS, fit=True)
    right = (valuation_card(t, r, pos) if pos else "") + gates_card(t, r) + news_card(news)
    body = (STYLE + '<div class="stack-s">%s<div class="two">'
            '<div class="stack-s">%s</div><div class="stack-s">%s</div></div></div>%s'
            % (hero(t, r, plan, pos), left, right, FIT_SCRIPT % (TIMELINE_FIT_MIN, NEWS_ROWS)))
    return web_theme.page("RH Agent · %s" % t, "dashboard", body, base=base,
                          parents=[("Dashboard", base + "index.html")], crumb=_e(t))


def hero(t: str, r: dict, plan: dict, pos) -> str:
    import agent_web as aw
    info = r["info"]
    where = " · ".join(_e(x) for x in (info.get("sector"), info.get("industry"),
                                       info.get("country")) if x)
    co = '<span class="hco">%s</span>' % _e(info["company"]) if info.get("company") else ""
    if pos:
        badges = aw._badges_html(r["badges"] if r.get("badges") is not None
                                 else aw.watch_badges(pos, base=plan.get("generated_for")))
        pl = pos.get("pnl_pct")
        right = ('<div class="px">%s%s</div><div class="sub">%g shares · avg %s · value %s</div>'
                 % (_money(pos.get("price")),
                    ' <span class="pill %s">%+.1f%%</span>' % ("up" if pl >= 0 else "down", pl)
                    if pl is not None else "",
                    pos["shares"], _money(pos.get("avg_price")),
                    _money((pos.get("price") or 0) * pos["shares"])))
    else:
        badges = ""
        pend = next((o for o in plan.get("open_buys") or [] if o["ticker"] == t), None)
        last = next((s for s in reversed(r["series"]) if s.get("price")), None)
        right = ('<div class="px">%s</div><div class="sub">%s</div>'
                 % (_money(last["price"]) if last else "",
                    "Buy pending: %g @ $%.2f" % (pend["shares"], pend["price"]) if pend
                    else "Not held now" + (" · last price %s" % last["date"] if last else "")))
    # pills stacked above the company name, beside the ticker (2026-11-12)
    side = '<span class="hcol">%s%s</span>' % (badges, co) if badges or co else ""
    return ('<div class="card"><div class="hero"><div><div class="htk">%s%s</div>'
            '<div class="co">%s</div></div><div>%s</div></div></div>'
            % (_e(t), side, where, right))


def valuation_card(t: str, r: dict, pos: dict) -> str:
    exit_price = pos.get("exit_price") or next(
        (s["exit_price"] for s in reversed(r["series"]) if s.get("exit_price")), None)
    fair, bb, p = pos.get("fair"), pos.get("buy_below"), pos.get("price")
    bar = ""
    if fair and p:
        lo = fair / 2.0
        at = lambda v: max(0.0, min(100.0, (v - lo) / (fair - lo) * 100))  # noqa: E731
        bar = ('<div class="track vbar"><div class="tick" style="left:%.1f%%"></div>%s'
               '<div class="dot" style="left:calc(%.1f%% - 5px)"></div></div>'
               % (at(bb or lo), '<div class="cost" style="left:%.1f%%"></div>'
                  % at(pos["avg_price"]) if pos.get("avg_price") else "", at(p)))
    runway = ("%+.0f%% to exit" % ((exit_price / p - 1) * 100)) if exit_price and p else ""
    return ('<div class="card"><h3>Valuation<span>%s</span></h3>%s<div class="kv">'
            '<div>Fair value</div><div>%s</div><div>Buy-below</div><div>%s</div>'
            '<div>Exit</div><div>%s</div><div>Next report</div><div>%s</div></div></div>'
            % (runway, bar, _money(fair), _money(bb), _money(exit_price),
               _e(r["info"].get("earnings_date") or pos.get("earnings_date") or "—")))


# --- gates with their trend (2026-11-12) ---------------------------------------------------
# Each gate shows today's figure, an arrow for its move over the last TREND_BACK snapshots
# (green when it moves away from the gate, red toward it), and a sparkline with the gate as a
# dashed line. The rank gets the same arrow: up the list is green.
TREND_BACK = 5
FLAT_PCT = 1.0


def _gates():
    import universe_screen as us
    return [("P/E", "pe", "%.2f", us.MAX_PE, "≤ %g" % us.MAX_PE, -1,
             lambda v: us.MIN_PE <= v <= us.MAX_PE),
            ("ROE %", "roe_pct", "%.1f", us.MIN_ROE_PCT, "≥ %g" % us.MIN_ROE_PCT, 1,
             lambda v: v >= us.MIN_ROE_PCT),
            ("Debt/eq", "debt_eq", "%.2f", us.MAX_DEBT_EQ, "≤ %g" % us.MAX_DEBT_EQ, -1,
             lambda v: v <= us.MAX_DEBT_EQ),
            ("Margin %", "profit_margin_pct", "%.1f", us.MIN_PROFIT_MARGIN_PCT,
             "≥ %g" % us.MIN_PROFIT_MARGIN_PCT, 1, lambda v: v >= us.MIN_PROFIT_MARGIN_PCT)]


def trend(vals: list, better: int, fmt: str) -> str:
    """An arrow pill for the move over TREND_BACK snapshots; '' without enough history."""
    vs = [v for v in vals if isinstance(v, (int, float))]
    if len(vs) <= TREND_BACK:
        return ""
    now, then = vs[-1], vs[-1 - TREND_BACK]
    d = now - then
    tip = "%d snapshots ago: %s" % (TREND_BACK, fmt % then)
    if (then and abs(d) / abs(then) * 100 < FLAT_PCT) or fmt % abs(d) == fmt % 0:
        return '<span class="gtr flat" title="%s">→ flat</span>' % tip
    return ('<span class="gtr %s" title="%s">%s %s</span>'
            % ("good" if (d > 0) == (better > 0) else "bad", tip, "▲" if d > 0 else "▼",
               fmt % abs(d)))


def rank_trend(figs: list) -> str:
    ranks = []
    for f in figs:
        m = re.search(r"rank #(\d+)", f.get("status") or "")
        ranks.append(int(m.group(1)) if m else None)
    if len(ranks) <= TREND_BACK or ranks[-1] is None or ranks[-1 - TREND_BACK] is None:
        return ""
    then = ranks[-1 - TREND_BACK]
    d = then - ranks[-1]                                 # places climbed
    tip = "%d snapshots ago: #%d" % (TREND_BACK, then)
    if not d:
        return ' <span class="gtr flat" title="%s">→ same</span>' % tip
    return (' <span class="gtr %s" title="%s">%s %d</span>'
            % ("good" if d > 0 else "bad", tip, "▲" if d > 0 else "▼", abs(d)))


def spark(vals: list, gate: float) -> str:
    vs = [v for v in vals if isinstance(v, (int, float))]
    if len(vs) < 2:
        return ""
    lo, hi = min(vs + [gate]), max(vs + [gate])
    pad = (hi - lo) * .15 or 1.0
    lo, hi = lo - pad, hi + pad
    W, H = 120, 28

    def y(v):
        return H - (v - lo) / (hi - lo) * H
    pts = " ".join("%.1f,%.1f" % (W * i / (len(vs) - 1), y(v)) for i, v in enumerate(vs))
    return ('<svg viewBox="0 0 %d %d" class="spk" preserveAspectRatio="none">'
            '<line x1="0" x2="%d" y1="%.1f" y2="%.1f" class="g"/><polyline points="%s"/></svg>'
            % (W, H, W, y(gate), y(gate), pts))


def gates_card(t: str, r: dict) -> str:
    figs = r["figures"]
    if not figs:
        return ('<div class="card"><h3>Gates</h3><p class="muted small">No briefing rows '
                'yet.</p></div>')
    tiles = []
    for name, key, fmt, gate, rule, better, ok in _gates():
        vals = [f.get(key) for f in figs]
        cur = vals[-1]
        tiles.append('<div class="gt"><div class="muted small">%s <span class="dim">%s</span>'
                     '</div><div class="gv%s">%s %s</div>%s</div>'
                     % (name, rule, "" if cur is not None and ok(cur) else " bad", _f(cur, fmt),
                        trend(vals, better, fmt), spark(vals, gate)))
    last = figs[-1]
    more = ('<a class="more" href="%s-figures.html">All %d days →</a>' % (_e(t), len(figs))
            if len(figs) > GATE_ROWS else "")
    return ('<div class="card"><h3>Gates<span>today, with the trend</span></h3>'
            '<div class="gates">%s</div><div class="muted small" style="margin-top:8px">'
            '%s%s · forward P/E %s</div>%s</div>'
            % ("".join(tiles), _e(last.get("status") or ""), rank_trend(figs),
               _f(last.get("forward_pe")), more))


NEWS_ROWS = 8                   # headlines shown without the fit script
NEWS_FIT_MAX = 30              # headlines on the page for the fit script to draw on


def news_for(snapshot_dir: str, t: str, today: str) -> list:
    """The name's headlines from the news ledger, newest first, over PAGE_DAYS."""
    led = _read(os.path.join(snapshot_dir, "news.json")) or {}
    cut = (datetime.date.fromisoformat(today) - datetime.timedelta(days=PAGE_DAYS)).isoformat()
    return sorted((x for x in led.get(t) or [] if (x.get("when") or "") >= cut),
                  key=lambda x: x.get("when") or "", reverse=True)


def news_card(news: list) -> str:
    """Newest first. NEWS_ROWS show; up to NEWS_FIT_MAX more ride along hidden, for FIT_SCRIPT
    to show or hide so the two columns end level."""
    rows = "".join(
        '<div class="nw-row"%s><div class="nw-meta">%s%s</div><div class="nw-h">%s%s</div></div>'
        % ("" if n < NEWS_ROWS else ' style="display:none"',
           _e((x.get("when") or "")[5:10]), " · " + _e(x["source"]) if x.get("source") else "",
           _e(x.get("headline")), "".join(' <span class="pill down">%s</span>' % _e(f.upper())
                                          for f in x.get("flags") or []))
        for n, x in enumerate(news[:NEWS_FIT_MAX]))
    return ('<div class="card" id="news"><h3>News<span>%d headline%s</span></h3>%s</div>'
            % (len(news), "" if len(news) == 1 else "s",
               rows or '<p class="muted small">No headlines in the last %d days.</p>'
               % PAGE_DAYS))


STYLE = ('<style>.stbl{width:100%;border-collapse:collapse;font-size:12px}.stbl td,.stbl th'
         '{padding:5px 6px;border-top:1px solid var(--line);text-align:left;vertical-align:top}'
         '.stbl th{font-weight:400;color:var(--dim);border-top:0}.stbl .num{text-align:right}'
         '.stbl td.wrap{white-space:normal}.stbl td.nw{white-space:nowrap}'
         '.stack-s{display:flex;flex-direction:column;gap:12px;min-width:0}'
         '.two{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);gap:12px;'
         'align-items:stretch}.two>.stack-s>.card:last-child{flex:1}'
         '.hero{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;'
         'flex-wrap:wrap}.htk{font-size:26px;font-weight:700;letter-spacing:.02em;display:flex;'
         'align-items:last baseline;line-height:1.1}.htk .hcol{display:flex;flex-direction:column;'
         'align-items:flex-start;gap:3px;margin-left:12px}'
         '.htk .hco{font-size:14px;font-weight:400;letter-spacing:0;color:var(--dim)}'
         '.htk .badges{margin:0 0 0 -5px;vertical-align:0}.co{color:var(--mid);font-size:12px;margin-top:4px}'
         '.px{font-size:26px;font-weight:600;text-align:right}.px .pill{font-size:13px;'
         'vertical-align:4px}.sub{font-size:12px;color:var(--dim);text-align:right}'
         '.vbar{margin:4px 0 14px}.kv{display:grid;grid-template-columns:1fr 1fr;gap:6px 14px;'
         'font-size:12.5px}.kv div:nth-child(odd){color:var(--dim)}'
         '.kv div:nth-child(even){text-align:right}'
         '.gates{display:grid;grid-template-columns:1fr 1fr;gap:12px}.gt .gv{font-size:17px;'
         'font-weight:600;margin:2px 0;white-space:nowrap}.gt .gv.bad{color:var(--down)}'
         '.gtr{font-size:11px;font-weight:500;margin-left:6px;vertical-align:2px;padding:1px 6px;'
         'border-radius:6px}.gtr.good{color:var(--up);background:var(--up-bg)}'
         '.gtr.bad{color:var(--down);background:var(--down-bg)}'
         '.gtr.flat{color:var(--dim);background:var(--soft)}'
         '.spk{width:100%;height:28px;display:block}.spk polyline{fill:none;stroke:var(--accent);'
         'stroke-width:1.6;vector-effect:non-scaling-stroke}.spk .g{stroke:var(--down);'
         'stroke-dasharray:3 3;opacity:.6;vector-effect:non-scaling-stroke}.dim{color:var(--dim)}'
         '.nw-row{padding:8px 0;border-top:1px solid var(--line)}.nw-row:first-of-type'
         '{border-top:0;padding-top:0}.nw-meta{font-size:11px;color:var(--dim)}'
         '.nw-h{font:13px/1.45 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",sans-serif;'
         'color:var(--ink);margin-top:2px}'
         '.more{display:block;margin-top:8px;font-size:12px}</style>')
_KIND = {"fill": ("filled", "up", 0), "order": ("order", "accent", 1), "note": ("note", "dim", 2),
         "analyst": ("analyst", "warn", 3)}


def _day(d: str, full: bool) -> str:
    return d if full or len(d) < 10 else d[5:]


def figures_card(t: str, r: dict, limit=None) -> str:
    """The gate figures, newest first; `limit` rows with a link to the rest, or all."""
    rows = r["figures"][::-1]
    shown = rows[:limit] if limit else rows
    body = "".join(
        '<tr><td class="nw">%s</td><td class="num">%s</td><td class="num">%s</td>'
        '<td class="num">%s</td><td class="num">%s</td><td class="num">%s</td>'
        '<td class="num">%s%s</td></tr>'
        % (_day(f["date"], not limit), _f(f["pe"]), _f(f["forward_pe"]),
           _f(f["roe_pct"], "%.1f"), _f(f["debt_eq"]), _f(f["profit_margin_pct"], "%.1f"),
           _e(f["status"]), ' <span class="pill down">%s</span>' % _e("/".join(f["broken"]))
           if f["broken"] else "")
        for f in shown)
    more = ('<a class="more" href="%s-figures.html">All %d days →</a>' % (_e(t), len(rows))
            if limit and len(rows) > limit else "")
    return ('<div class="card"><h3>Screen figures<span>gates: P/E 5–%s · ROE ≥ %s%% · debt/eq '
            '≤ %s · margin ≥ %s%%</span></h3><table class="stbl"><thead><tr><th>Day</th>'
            '<th class="num">P/E</th><th class="num">Fwd P/E</th><th class="num">ROE %%</th>'
            '<th class="num">Debt/eq</th><th class="num">Margin %%</th>'
            '<th class="num">Screen</th></tr></thead><tbody>%s</tbody></table>%s</div>'
            % (_gate("MAX_PE"), _gate("MIN_ROE_PCT"), _gate("MAX_DEBT_EQ"),
               _gate("MIN_PROFIT_MARGIN_PCT"),
               body or '<tr><td colspan="7" class="muted">No briefing rows yet.</td></tr>', more))


def folded(events: list) -> list:
    """Newest first; the same note on consecutive rows folds into one, with its day span and
    count (the exit-lowering note repeats every evening until the count moves)."""
    ev = sorted(events, key=lambda e: (e[0], _KIND[e[1]][2]), reverse=True)
    out = []
    for d, k, txt in ev:
        if out and out[-1]["k"] == k and out[-1]["t"] == txt:
            out[-1]["n"] += 1
            out[-1]["first"] = d
            continue
        out.append({"d": d, "first": d, "k": k, "t": txt, "n": 1})
    return out


FIT_SCRIPT = """<script>(function(){
var two=document.querySelector('.two'),card=document.getElementById('activity');
if(!two||!card)return;var L=two.children[0],R=two.children[1],min=%d,NEWS=%d,NMIN=1;
var acts=[].slice.call(card.querySelectorAll('tbody tr')),link=card.querySelector('.more');
var news=[].slice.call(document.querySelectorAll('#news .nw-row'));
var total=parseInt(card.getAttribute('data-total'),10)||acts.length;
function H(e){return e.getBoundingClientRect().height}
function vis(r,on){r.style.display=on?'':'none'}
function nearest(rows,k,longer,shorter){
/* rows[k] is the first hidden one: show it if overshooting beats the gap left */
if(k>=rows.length)return k;var gap=H(shorter)-H(longer);vis(rows[k],true);
if(H(longer)-H(shorter)>gap){vis(rows[k],false);return k}return k+1}
function fit(){two.style.alignItems='start';acts.forEach(function(r){vis(r,true)});
news.forEach(function(r,j){vis(r,j<NEWS)});
var i=acts.length;while(i>min&&H(L)>H(R)){vis(acts[--i],false)}
if(i<acts.length)i=nearest(acts,i,L,R);
var k=Math.min(NEWS,news.length);
if(i==acts.length&&H(R)>H(L)){
/* activity ran out: drop headlines until the right column comes back up to the left */
while(k>NMIN&&H(R)>H(L)){vis(news[--k],false)}
if(H(R)<H(L))k=nearest(news,k,R,L)}
else if(H(L)>H(R)){
/* activity at its minimum and still taller: add headlines */
while(k<news.length&&H(R)<H(L)){vis(news[k++],true)}
if(H(R)>H(L)){vis(news[--k],false);k=nearest(news,k,R,L)}}
two.style.alignItems='';if(link)link.style.display=i<total?'':'none'}
fit();window.addEventListener('resize',fit)})()</script>"""


def timeline_card(t: str, r: dict, limit=None, fit=False) -> str:
    """Fills, orders, notes and analyst lines, newest first, repeats folded; `limit` rows or
    all. With `fit`, up to TIMELINE_FIT_MAX rows go on the page and FIT_SCRIPT shows the
    count that ends the column closest to the right one's bottom: one row more when it
    overshoots by less than the gap it fills (the right column's last card then stretches)."""
    ev = folded(r["events"])
    shown = ev[:TIMELINE_FIT_MAX if fit else limit] if limit else ev
    body = "".join(
        '<tr><td class="muted nw">%s</td><td><span class="pill %s">%s</span></td>'
        '<td class="wrap">%s%s</td></tr>'
        % (_e(_day(x["d"], not limit)) if x["n"] == 1 else "%s – %s" % (
            _e(_day(x["first"], not limit)), _e(_day(x["d"], not limit))),
           _KIND[x["k"]][1], _KIND[x["k"]][0], _e(x["t"]),
           ' <span class="muted small">×%d</span>' % x["n"] if x["n"] > 1 else "")
        for x in shown)
    more = ('<a class="more" href="%s-timeline.html">All %d entries →</a>' % (_e(t), len(ev))
            if limit and len(ev) > limit else "")
    return ('<div class="card" id="activity" data-total="%d"><h3>Activity<span>newest first · '
            'repeats folded</span></h3><table class="stbl"><tbody>%s</tbody></table>%s</div>'
            % (len(ev), body or '<tr><td class="muted">Nothing yet.</td></tr>', more))


def render_full(t: str, r: dict, which: str, base: str = "../") -> str:
    """The overflow page: every row of one table."""
    import web_theme
    card = figures_card(t, r) if which == "figures" else timeline_card(t, r)
    title = "Screen figures" if which == "figures" else "Activity"
    return web_theme.page("RH Agent · %s %s" % (t, title.lower()), "dashboard",
                          STYLE + '<div class="stack-s">%s</div>' % card, base=base,
                          parents=[("Dashboard", base + "index.html"), (t, t + ".html")],
                          crumb=_e(title))


def _gate(name):
    import universe_screen as us
    return "%g" % getattr(us, name)


def _fill_info(data: dict, names, snapshot_dir: str) -> None:
    """Company, sector, industry and country from the newest universe snapshot for a page
    whose run records lack them (a held name outside the screen's records)."""
    try:
        import universe_source as usrc
        path = usrc.newest_local(snapshot_dir)
        rows = {r.get("ticker"): r for r in usrc.load_local(path)[1]} if path else {}
    except Exception:
        return
    for t in names:
        info, row = data[t]["info"], rows.get(t) or {}
        for k in ("company", "sector", "industry", "country"):
            if not info.get(k) and row.get(k):
                info[k] = row[k]


def write_pages(runs_dir: str, web_dir: str, plan: dict, snapshot_dir: str = None,
                badges: dict = None) -> int:
    """`badges`: each holding's Book badges, {ticker: [(label, class, title)]}, so the
    stock page shows the same pills as the Book. Passed in rather than read from
    agent_web, which runs as __main__ and so is a different module from `import agent_web`."""
    import agent_web as aw
    data = collect(runs_dir)
    snapshot_dir = snapshot_dir or os.path.expanduser("~/stock_agent_snapshots")
    today = plan.get("generated_for") or datetime.date.today().isoformat()
    out = os.path.join(web_dir, "stock")
    os.makedirs(out, exist_ok=True)
    names = pages_for(data, plan, today)
    _fill_info(data, names, snapshot_dir)
    for t in names:
        if badges and t in badges:
            data[t]["badges"] = badges[t]
    for t in names:
        aw.write_page(render(t, data[t], plan, news=news_for(snapshot_dir, t, today)), out,
                      "%s.html" % t)
        # Overflow pages, written only when the stock page cuts its table short.
        if len(data[t]["figures"]) > GATE_ROWS:
            aw.write_page(render_full(t, data[t], "figures"), out, "%s-figures.html" % t)
        if len(folded(data[t]["events"])) > TIMELINE_ROWS:
            aw.write_page(render_full(t, data[t], "timeline"), out, "%s-timeline.html" % t)
    return len(names)
