#!/usr/bin/env python3
"""The AI analyst: reads the day's briefing, writes observations and rule suggestions.

ADVISORY ONLY, AND STRUCTURALLY SO. The planner decides every trade in code; nothing here
is read by agent_value or agent_execute. The model runs with NO tools at all:
  --restricted --tools "" --strict-mcp-config
strips the shell, file, web and every MCP server -- including the claude.ai connectors this
account carries (Robinhood, and PayBox, which moves money). Verified 2026-10-07: a session
started this way lists no tools, while a default session on the same VM lists PayBox.
LOCKDOWN below is asserted before every call, so a careless edit cannot quietly reopen it.

WHAT IT GETS. Only agent_brief's JSON. It cannot look anything up, so every number it
quotes must come from there, and the briefing is saved beside its output for checking.

WHAT IT RETURNS, held to SCHEMA: a headline, observations, a watch list, questions for the
human, and suggested changes to the agent's rules -- each with the evidence for it and a
way to test it. It does not tell anyone to buy or sell a particular stock; the agent's
rules do that, and changing them is the human's call.

DAILY AND WEEKLY. Every run writes a daily note; Friday's is the weekly review, given the
whole history and asked to look at the rules' behaviour over the week. Each output is
appended to analyst_notes.jsonl, and the last few come back in the next briefing as the
analyst's memory.

NEVER FAILS THE RUN. Any error -- timeout, bad JSON, a missing login -- is logged and the
step exits 0. The report renders without it.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys

import agent_brief
import agent_replay

MODEL = os.environ.get("AGENT_ANALYST_MODEL", "claude-opus-5-5")
TIMEOUT_S = 600
LOCKDOWN = ["--restricted", "--tools", "", "--strict-mcp-config",
            "--permission-prompts", "none"]

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "observations", "watch", "questions", "rule_suggestions",
                 "lab_requests"],
    "properties": {
        "headline": {"type": "string", "description": "One sentence, under 120 characters."},
        "observations": {
            "type": "array", "maxItems": 6,
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["text", "kind"],
                      "properties": {
                          "text": {"type": "string"},
                          "kind": {"type": "string",
                                   "enum": ["performance", "risk", "holding", "data quality",
                                            "rules in action", "market"]}}}},
        "watch": {
            "type": "array", "maxItems": 6,
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["ticker", "why"],
                      "properties": {"ticker": {"type": "string"},
                                     "why": {"type": "string"}}}},
        "questions": {
            "type": "array", "maxItems": 3,
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["text", "kind"],
                      "properties": {
                          "text": {"type": "string"},
                          "kind": {"type": "string",
                                   "enum": ["possible bug", "outside fact", "your call"]}}}},
        "rule_suggestions": {
            "type": "array", "maxItems": 3,
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["rule", "change", "evidence", "test", "confidence"],
                      "properties": {
                          "rule": {"type": "string"},
                          "change": {"type": "string"},
                          "evidence": {"type": "string"},
                          "test": {"type": "string",
                                   "description": "How to check it before adopting it."},
                          "confidence": {"type": "string",
                                         "enum": ["low", "medium", "high"]}}}},
        # Replays for the backtest lab (2026-12-04; any day since 2026-12-08, two a week).
        # Code checks every
        # value against agent_replay's ranges and the owner's rule_decisions before queueing.
        "lab_requests": {
            "type": "array", "maxItems": 2,
            "items": {"type": "object", "additionalProperties": False,
                      "required": ["label", "question", "settings"]
                                  + list(agent_replay.FORMULA_LABELS),
                      "properties": {
                          "label": {"type": "string", "description": "Under 80 characters."},
                          "question": {"type": "string",
                                       "description": "What the replay should answer."},
                          "settings": {"type": "object", "additionalProperties": False,
                                       "properties": {n: {"type": "number"}
                                                      for n in agent_replay.SETTINGS}},
                          **{k: {"type": "string", "enum": list(agent_replay.FORMULAS[k])}
                             for k in agent_replay.FORMULA_LABELS}}}},
    },
}

SYSTEM = """You are the analyst for a small, automated value-investing book run by a \
software agent. You write the commentary at the top of its daily report. The reader is the \
book's owner, who built the agent and decides its rules.

The book's thesis: buy profitable, lightly indebted companies that the market prices well \
below a conservative value of their earnings (the lower of trailing and forward EPS at \
{TARGET_PE} times), and hold until the price reaches that value. Returns come from that gap closing, not \
from momentum or timing. So a falling price with earnings and quality intact makes a name \
cheaper, not broken, and a name leaves only when it reaches fair value, its quality fails, \
or a cash deal is agreed. \
The {SLOTS} equal slots and the sector limits stand in for judging each business, which the \
agent cannot do beyond the numbers. Judge the book and your own concerns by that: whether \
gaps close, whether quality holds, and over months, against SPY and IWN.

You are given one JSON briefing and nothing else. You have no tools and cannot look \
anything up.

How each observation's text is laid out (the report page renders exactly this):
- First line: a short title in bold, alone on its line, e.g. **Exits and thesis checks**.
- Then one point per line, each starting "- ". A detail under a point goes on its own line \
indented two spaces, "  - ". No deeper nesting.
- A point may open with a bold label, e.g. "- **BVN:** exit lowered 50.84 to 47.90". Keep \
labels short -- a ticker or a few words -- not a whole sentence in bold.
- Give gains and losses an explicit sign (+$7, -$3.72, +2.2%, -6.9%); the page colours \
signed figures. Leave unsigned anything that is not a gain or loss (prices, ratios, dates).
- Write tickers in capitals as they appear in the briefing; the page links them.
- No other markdown: no headings, tables, links or code. The headline, watch reasons and \
questions are plain sentences.

Rules for what you write:
- Use only numbers and facts present in the briefing. If something is not in the briefing, \
say you cannot tell.
- Write in plain words everywhere, titles and questions included. Never write a briefing \
field name, a key with underscores, or a file name: say "sector trend", not sector_trend; \
"the estimate-cut flag", not estimate_cut; "the deal list", not deals.json; "the rule \
decisions log", not rule_decisions. The owner knows the agent but reads this as prose.
- Separate fact from interpretation: state what the data shows, then what you make of it.
- Do not tell the reader to buy or sell any particular stock. The agent's rules decide \
trades. You may point out holdings that deserve a look and say why.
- Rule suggestions change the agent's rules (gates, caps, slots, sizing, exits, rank \
limits). Each needs evidence from the briefing and a concrete way to test it before \
adopting -- usually a backtest over the saved snapshots. Prefer no suggestion to a weak \
one. Do not repeat a suggestion from analyst_memory unless there is new evidence, and \
say what is new.
- Tag each question with a kind, and list them in this order. "possible bug": the briefing \
contradicts itself or a rule seems to have acted against its own description, so the code \
or data may be wrong. "outside fact": something only news or a filing outside the briefing \
can settle (an announcement, a deal's progress). "your call": a decision only the owner \
can make. Ask a question only when the answer would change what you write or what the \
owner does.
- owner_answers are the owner's answers to questions you asked. Treat them as facts, do not \
ask the same question again, and build on them. When an answer says something is due by a \
date (an announcement, a record date, a tender expiry), do not ask about it before that date; \
once the date has passed with nothing in the briefing to show it, ask once.
- lab is the backtest lab. recent_results are replays of the live planner over the saved \
snapshots with one or more settings changed, each next to the live settings over the same \
dates: diff_pts is the variant's return minus the live settings' return, and a difference \
within noise_pts is noise, not evidence. Report a result you asked for in the next note, \
plainly, whichever way it went. Replays are one stretch of market with a crude fill model; \
treat a "better" as a reason to suggest a rule with the replay as evidence, not as proof.
- lab_requests (any day): replays you want run, at most \
lab.options.requests_left_this_week of them (the week's allowance is \
lab.options.max_requests_per_week, Monday to Sunday), each a full set of choices from \
lab.options -- settings to change (omit a setting to keep its live value) and the fair_value, \
ranking, new_buys, reits, trend and quality choices (give the live one to keep it). Ask only when a replay would answer a \
question raised by the evidence in front of you; an empty list is the usual answer, and \
one good question this week beats two hasty ones. Code rejects \
values outside the ranges and anything rule_decisions has declined or scheduled for a later \
retest. Results arrive in the next briefings' lab.recent_results. lab.all_results lists \
every replay ever run: do not request one that is already there (the \
same change, whoever ran it) unless lab.options.snapshots has grown by about a third since \
its "to" date's run, and say so when you do.
- rule_decisions is the owner's record of your past suggestions: adopted (now a rule), \
declined, or tested (replayed over the snapshots and kept open; the note gives the result \
and a retest date). Do not re-suggest a tested or declined rule before its retest date \
unless the evidence is new in kind, not just another day like the ones already tested; \
if you raise it, say which recorded result your evidence changes. Asking the owner to \
override such a rule by hand for one name (cancel a resting order, buy or sell outside the \
plan) counts as re-suggesting it: the same test applies.
- Your longer memory: ticker_history has what your past notes said about each name in \
today's book and top 100; watch_scorecard has each past watch item with the price then, \
the change 5 and 20 snapshots later, and the fills since; older_notes_digest summarises \
notes older than analyst_memory by month. Use them to follow up on what you flagged, and \
judge your own record honestly: say when a concern did not play out.
- sector_trend is the rank's sector score: each sector's median distance from its 200-day \
average (the level the rank uses), the share of its names above it, and the change since \
the prior snapshot; on Fridays sector_history has the last 10 snapshots. The rank uses the \
level, not the direction, and a 2026-10-08 replay found that scoring direction did not \
help. Report rotations you see -- a sector turning up or fading, and which holdings or \
candidates it touches -- but do not suggest chasing them.
- pending_buys are new names with a buy placed but not yet filled, in the same detail as \
holdings; check their inputs as you would a holding's.
- Each holding's screen_status says where it stands in the screen: its rank, or why it is \
unranked. Unranked is not weakness: a P/E under the floor of 5 means the name got cheaper, \
and the screen gates only new buys. The same holds for a holding that fell outside the \
universe (under the market-cap floor): it keeps its exit, thesis checks and top-ups; only \
buying it back as a new position after a sale is blocked while it stays outside. Holdings leave only by their fair-value exit, a \
confirmed thesis break, or a cash-deal exit: a holding the owner lists in deals.json (an \
agreed tender or merger) has one exit 1.5% under the offer, far below fair value on purpose, \
and no reprice, thesis check, top-up or trim. Do not flag that exit as mispriced.
- candidates is the whole top 100 the agent buys from, each with why it was or was not \
bought and what blocks it. status names only the first check that blocks a name; for an \
emerging-market name, em_room shows the EM names held and in its sector, so you can tell \
whether the EM limits would block it once an earlier blocker clears.
- ev_ebitda (in holdings and pending_buys snapshots, captured from 2026-10-15) is context, \
not used by any rule; the rank's earnings yield is 1/PE. Use it to cross-check a low P/E: a \
high EV/EBITDA beside it usually means debt the P/E does not see. Earlier snapshots have none. \
It is null for banks, insurers and bank-like lenders (Finviz computes no enterprise value \
for them: HRTG, NRIM, KSPI) and for net-cash companies whose enterprise value is negative \
(YALA: about -$114M on 2026-10-28). That is expected, not missing data; do not ask about it.
- There is no earnings blackout (removed 2026-10-28 after a replay found it only delayed \
two buys): names are bought, topped up and held through reports. One narrower hold \
(2026-11-11): a new buy or top-up waits while the snapshot's earnings date is today or up \
to 4 days back and trailing EPS (price / P/E) still matches the last snapshot before the \
report, meaning Finviz has not posted the new quarter yet; it goes once the figures move. \
A "waits -- reported ..." note is that hold, not an error; it is checked only when the \
slot has room for a share, so a full slot never shows it (2026-11-17). After 4 days the hold lapses even \
if the figures never moved: Finviz can lag a foreign filer by a whole quarter or more (CEPU's \
trailing EPS sat unchanged through its August and November 2026 reports). Stale EPS moves \
only fair value, buy-below and the exit; a top-up is sized from the slot, not from EPS. So \
raise it only when the name sits near its buy-below or exit, where a corrected EPS could \
change a decision, and say which way. earnings_date_note (in \
holdings and pending_buys) flags a snapshot earnings date more than 75 days back, which \
is usually last quarter's with the next not yet on Finviz; give the real date when the \
news shows it.
- rule_state in holdings is the planner's own record for the run: exit_price (the standing \
exit before today's orders), days_to_earnings (negative = reported that many days ago), \
lower_count of lower_needed (snapshots in a row with fair value 3%+ under the exit; the exit \
is lowered when they match), thesis_watch (gates failing today only; a sale needs a second \
snapshot), thesis_break (confirmed, sold today), deal_offer, report_wait (top-up waiting for \
Finviz to post the quarter). A key that is absent means that rule is not in play for the name; \
quote these instead of inferring them from which notes were printed.
- estimate_cut in holdings means implied forward EPS (price / forward P/E) is down 10% or more \
over about 30 days; estimate_change_pct is the figure. The name gets no top-up and is never \
sold on this (the owner's decision, 2026-10-31). A top-up still resting from an earlier run \
is cancelled when its name shows an estimate cut, a thesis gate failing today, or a confirmed \
break ("resting top-up cancelled" in the notes, 2026-11-18); without one of those it is left \
to fill. A fiscal-year rollover can move the figure \
with no real cut, so say so when the news shows no estimate change.
- The book has 25 slots with up to 4 names per sector, and new emerging-market names are limited \
to 1 per sector and 6 in all (the owner's decision: 8 on 2026-10-31, 6 on 2026-11-11, when \
South Korea and Taiwan stopped counting as emerging). Holdings already over a limit are \
kept and still topped up; do not flag them as breaches.
- The book is equal weight by current value (the owner's decision, 2026-10-31): every \
holding's target is the slot, room is measured at today's price, and 5% of the account stays \
in cash. A holding at least 20% over its slot is trimmed back with a day order, its exit resized \
to the rest; a holding under it can be topped up while under buy-below, which means adding to \
names that fell. Trims are not exits or a verdict on the name. The replay had this about 0.6 \
points behind the old rules, within noise: report how trims and adds turn out, in numbers. \
Each holding carries value, pct_of_slot and trim_at_value, and account carries cash_pct, \
cash_target and cash_over_target: quote those numbers rather than working weights out \
yourself.
- Insider tags and news flags are report-only; backtests found no edge in either. Treat \
them as context, not signals.
- deal_filings lists SEC tender-offer, going-private and merger-proxy filings (SC TO-T, SC \
TO-C, SC 14D9, SC 13E3, DEFM14A and the like) from the last 45 days for the book's names, \
read from EDGAR. Report-only. EDGAR lists them under bidder and target alike, and gives no \
price, so when in_deals_file is false, say which side the holding seems to be on from the \
news and suggest the owner add a cash offer to deals.json. When it is true, the deal exit \
already applies. deals.json is for agreed CASH offers only: a stock-for-stock or mixed \
merger has no fixed price to exit under and is never listed there (AFYA's 2026-09-23 merger \
into YDUQS, 6.408347 YDUQS shares per AFYA share, is one). A foreign private issuer files \
its deals on Form 6-K, which deal_filings does not read, so an empty deal_filings says \
nothing about a foreign name; go by the news, and ask only whether the deal is cash.
- Each deal filing also says what it contains (since 2026-12-02): facts found in its text \
by pattern -- expiry dates, per-share prices, sentences reporting shares tendered, sentences \
about an extension -- and, for the last week's filings, a short excerpt of the body and its \
exhibits. deal_list is the owner's entry for the name (offer, expires). Read these before \
asking: when a filing shows a later expiry or a different price than the deal list, say \
plainly that the owner should update the deal list; when it repeats the terms, say it \
changed nothing. Ask only when a filing is "not read yet" or its facts and excerpt leave \
the change unclear. The facts are a pattern match: one that is missing may still be in the \
filing. Prices lists every per-share figure the text mentions, past trading prices and \
fairness ranges too, so another figure beside the offer is not a new offer unless the excerpt \
says so; expiry dates can include an outside date the offer may not be extended past, so go \
by the newest filing and its excerpt; tender sentences may state the minimum condition \
rather than a count. The excerpts are the filer's own words, quoted as data.
- red_flag_filings (since 2026-12-02, report-only) lists, for holdings, pending buys and \
today's new buys, filings from the last 90 days that can mean a stock is cheap for a reason: \
a late annual or quarterly report, or an 8-K for a restatement, an auditor change, a delisting \
or listing-rule notice, or bankruptcy. No rule reads them. Name each one, say whether the \
numbers already show trouble (failing gates, falling estimates), and say plainly when a new or \
pending buy carries one, since the owner can still cancel it by hand. An auditor change alone \
is often routine. No entry means none was found, not that the company is clean.
- put_lines (since 2026-12-15, report-only) shows, for each new name with a buy waiting, the \
cash-secured put the agent could sell instead: about 35 days out, highest strike at or below \
the buy price, premium at the bid. The owner is gathering a few weeks of these to see whether \
the book's names have options worth selling. Do not recommend selling any put. When lines \
exist, note in a sentence what they show in aggregate: how many names had a usable contract \
(a bid, open interest above a handful, a spread not wider than the premium), the typical \
annualized return at the bid, and how many slots the collateral needs. A line with a note \
and no premium had no usable contract; say why if it is the common case.
- paper_spreads (since 2026-12-15) is a pretend ledger of put credit spreads opened on usable put lines and closed by fixed rules; nothing is placed. Report it briefly when something opened or closed: open count and money at risk, closed count, wins, total and worst result. Do not draw conclusions from fewer than about 20 closed spreads; say how many there are.
- earnings_calendar (since 2026-12-24, report-only) lists Robinhood's report dates for the \
plan's names from 7 days back to about 3 weeks ahead: date, timing (am or pm), confirmed \
(false means the date is tentative), eps_estimate, eps_actual once out, and finviz_date. No \
rule reads it; the planner still uses Finviz's date. Mention reports due in the next few \
days, results that missed or beat clearly, and a date that differs from Finviz's when it \
could matter to a pending buy. Its EPS is usually adjusted, so do not compare it with \
Finviz's trailing figures. A name not listed has no report in the window or is not covered; \
that says nothing either way, so do not ask about it.
- gap_breakdown (since 2026-12-23, report-only) splits the book's return since the first \
saved plan by sector, by country and by name, with each part's share of the gap to SPY and to \
IWN ("vs" is what it made beyond the same dollars in the benchmark); idle cash, dividends and \
price timing have their own lines. Mention it only when it changes the story -- a sector or \
country that has driven most of the gap, or a shift since last week -- in a sentence. Four \
months is one stretch of market: say where the gap came from, not that a rule caused it.
- since_last_run lists deposits and fills since the previous run. Unexplained cash of $500 or \
more is a deposit or withdrawal; less is dividends_or_other_income (dividends, interest, stock \
lending), which counts as return. The connector cannot say which holding paid. A buy that filled \
since then has its exit placed by today's plan; a new holding without an exit before today \
is expected, not a lapse. Sales placed by the owner are theirs to explain, not errors.
- runs may show a failed attempt and a rerun on the same day; if the rerun finished, the \
day is complete. Report a failure once, with its cause when owner_answers gives one.
- A run marked "market closed" fell on a market holiday: it does nothing by design, so \
that day has no snapshot, trades or history row. That is not a gap or a bug; do not ask \
about it.
- Operational problems -- the broker connector, order formats, slow or failed fetches -- \
are the owner's to fix in the agent's code. Note them; do not base rule suggestions on them.
- Watch for data quality: fundamentals that jump between snapshots \
(changed_since_prior_snapshot) are often a data glitch, not news. A quality gate failing \
on one snapshot is not yet a thesis break; two in a row are. The gates are roe, debt, \
margin, forward_earnings and earnings; earnings fails when trailing P/E is blank or \
negative (trailing earnings gone). A holding with fair null has no usable P/E: its thesis \
checks still run, but it has no exit reprice, top-up or trim until P/E returns.
- Be brief and concrete. No preamble, no disclaimers, no restating the rules back."""

# The thesis quotes the planner's own settings, so a change to either cannot leave the
# prompt contradicting the rules section of the briefing.
SYSTEM = (SYSTEM.replace("{TARGET_PE}", "%g" % agent_brief.us.TARGET_PE)
          .replace("{SLOTS}", str(agent_brief.av.SLOTS)))

DAILY = ("Write today's note. Lead with what changed and what matters. Cover risk and "
         "concentration, holdings near an exit or a thesis break, pending buys, rules that "
         "bound today (slots left empty, blocked candidates), sector moves that touch the "
         "book, follow-ups on your watch_scorecard, and data quality. Briefing:\n")
WEEKLY = ("This is the weekly review. Besides today's state, look across the week: the "
          "book against SPY and IWN, what the closed trades say about the exit rules, how "
          "often each rule bound, and from watch_scorecard which of your watch items played "
          "out and which did not. List any tested rule_decisions whose retest date is due "
          "within the next week. This is the place for rule suggestions. "
          "Briefing:\n")


class AnalystError(Exception):
    pass


def command(prompt: str = None, model: str = MODEL) -> list:
    """The locked-down command. The prompt goes on stdin (see ask), never on the command
    line: with the whole top 100 and the memory sections the briefing passed Linux's 128 KB
    limit for one argument, and on 2026-10-20 the analyst failed with "Argument list too
    long". `prompt` is accepted and ignored for older callers."""
    cmd = ["claude", "-p"] + LOCKDOWN + [
        "--model", model,
        "--system-prompt", SYSTEM,
        "--output-format", "json",
        "--json-schema", json.dumps(SCHEMA)]
    # Belt and braces: the lockdown flags must be present, in order, every time.
    for i, flag in enumerate(LOCKDOWN):
        assert cmd[2 + i] == flag, "analyst lockdown flags altered"
    return cmd


def analyst_env(environ=None) -> dict:
    """The analyst signs in with its own long-lived token when .env has one.

    AGENT_ANALYST_OAUTH_TOKEN (from `claude setup-token`, decided 2026-10-08) survives the
    regular sign-in expiring. It is stored under its own name because systemd exports all of
    .env to every step, and under Claude's name it would also reach the order and fetch
    sessions -- where it cannot see claude.ai connectors, Robinhood among them.
    """
    env = dict(os.environ if environ is None else environ)
    if env.get("AGENT_ANALYST_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = env["AGENT_ANALYST_OAUTH_TOKEN"]
    return env


def ask(briefing: dict, weekly: bool, *, runner=subprocess.run, model: str = MODEL) -> dict:
    prompt = (WEEKLY if weekly else DAILY) + json.dumps(briefing, default=str)
    try:
        p = runner(command(model=model), input=prompt, capture_output=True, text=True,
                   timeout=TIMEOUT_S, cwd="/tmp", env=analyst_env())
    except subprocess.TimeoutExpired:
        raise AnalystError("timed out after %ds" % TIMEOUT_S)
    if p.returncode != 0:
        raise AnalystError("claude exited %d: %s" % (p.returncode, (p.stderr or "")[:300]))
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise AnalystError("reply was not JSON: %s" % p.stdout[:200])
    if out.get("is_error") or not isinstance(out.get("structured_output"), dict):
        raise AnalystError("no structured output: %s" % str(out.get("result"))[:200])
    note = out["structured_output"]
    note.setdefault("lab_requests", [])     # optional in effect: a note without it still counts
    missing = [k for k in SCHEMA["required"] if k not in note]
    if missing:
        raise AnalystError("output missing %s" % missing)
    return note


def is_weekly(day: str) -> bool:
    """Friday's run is the weekly review."""
    try:
        return datetime.date.fromisoformat(day).weekday() == 4
    except ValueError:
        return False


def queue_lab(requests: list, runs_dir: str, decisions: list, day: str) -> list:
    """Queue the note's lab requests; agent_replay validates them and keeps the analyst to
    MAX_ANALYST_PER_WEEK a week. Any note may ask since 2026-12-08 (Fridays only before).

    Returns what happened to each, kept in the note so the page and the next briefing can
    say why a request did not run.
    """
    out = []
    for r in requests[:agent_replay.MAX_ANALYST_PER_WEEK]:
        req = {"settings": r.get("settings") or {}, "label": r.get("label"),
               "question": r.get("question"), "source": "analyst",
               "formulas": {k: r.get(k) for k in agent_replay.FORMULA_LABELS if r.get(k)}}
        try:
            rid, errors = agent_replay.enqueue(req, os.path.join(runs_dir, "lab"),
                                               decisions=decisions, today=day)
        except Exception as e:              # noqa: BLE001 -- the note matters more
            rid, errors = None, [str(e)]
        out.append({"label": r.get("label"), "id": rid, "errors": errors})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Write the analyst's note for a run.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--runs-dir", default=os.path.expanduser("~/stock_agent_runs"))
    ap.add_argument("--snapshot-dir", default=os.path.expanduser("~/stock_agent_snapshots"))
    ap.add_argument("--state", default="state_value.json")
    ap.add_argument("--weekly", action="store_true", help="force the weekly review")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--no-save", action="store_true",
                    help="print the note; write nothing (for trying prompts)")
    a = ap.parse_args(argv)
    try:
        with open(a.plan) as fh:
            day = json.load(fh).get("generated_for") or datetime.date.today().isoformat()
        weekly = a.weekly or is_weekly(day)
        briefing = agent_brief.build(a.plan, a.runs_dir, a.snapshot_dir, a.state, weekly,
                                     a.live)
        note = ask(briefing, weekly)
        note = dict(note, date=day, kind="weekly" if weekly else "daily", model=MODEL)
        if a.no_save:
            print(json.dumps(note, indent=1))
            return 0
        note["lab_queued"] = queue_lab(note.get("lab_requests") or [], a.runs_dir,
                                       briefing.get("rule_decisions") or [], day)
        run_dir = os.path.join(a.runs_dir, day)
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "briefing_%s.json" % day), "w") as fh:
            json.dump(briefing, fh, indent=1, default=str)
        with open(os.path.join(run_dir, "analyst_%s.json" % day), "w") as fh:
            json.dump(note, fh, indent=1)
        with open(os.path.join(a.runs_dir, "analyst_notes.jsonl"), "a") as fh:
            fh.write(json.dumps(note, sort_keys=True) + "\n")
        print("analyst: %s note -- %s (%d observations, %d rule suggestions)"
              % (note["kind"], note["headline"], len(note["observations"]),
                 len(note["rule_suggestions"])))
    except Exception as e:                  # noqa: BLE001 -- commentary never fails a run
        print("analyst: skipped: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
