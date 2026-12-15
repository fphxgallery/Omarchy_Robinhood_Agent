#!/usr/bin/env python3
"""Pull what the broker holds into JSON files, and nothing else.

WHY THIS IS ITS OWN PHASE. agent_value.py is deliberately offline: it reads payload files
rather than a broker, which is what makes it testable against fixtures and incapable of
trading. Something still has to produce those files. This does, with read-only tools only
-- the allowlist below contains no order-placing tool at all, so a fetch run cannot trade
even if everything else about it goes wrong.

WHAT IT WRITES. Three files in the exact envelope the Robinhood API returns, because
portfolio_reconcile.py already consumes that shape and inventing a second one would mean
two parsers to keep in agreement.

ONE TOOL CALL PER INVOCATION, as in agent_execute.py and for the same reason: the model is
transport. It is handed a tool name and its arguments, and asked for the result verbatim.
It is never asked which orders matter or what the account looks like -- those are questions
with judgment in them, and judgment belongs in Python where it can be tested.

WHY ORDERS ARE PAGED. The broker's order feed is paginated newest-first, and this book's
open exits are months old -- the KSPI sell was placed on 2026-09-14. A single page would
quietly miss them once enough newer orders exist, and an exit this module failed to report
would read downstream as "no open exit", which plans a duplicate. Until 2026-12-15 each
live state was fetched on its own; that day the connector dropped the "state" argument
("unexpected additional properties") and the run stopped at fetch. Now one "open" group
query is read page by page, following the cursor, until the broker says there is no more.
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys

HALT_FILE = "HALT"

# The connector's tool prefix, which is a property of how the session names its MCP servers
# rather than of the broker. Overridable because a renamed connector should be a flag, not a
# patch -- the first live run failed on a guessed prefix, which is the right way for that to
# fail.
MCP_PREFIX = os.environ.get("AGENT_MCP_PREFIX", "mcp__claude_ai_robinhood__")


def tools(prefix: str = None) -> dict:
    """Read-only, and that is the point. No place_equity_order, no cancel_equity_order.

    Names are spelled out in full and never pattern-matched. The same session also carries
    mcp__claude_ai_PayBox__get_portfolio -- a different connector, which moves money, whose
    name ends in the same four words. An allowlist built from a wildcard would reach it.
    """
    p = prefix or MCP_PREFIX
    return {
        "positions": p + "get_equity_positions",
        "orders": p + "get_equity_orders",
        "portfolio": p + "get_portfolio",
        "quotes": p + "get_equity_quotes",
    }


TOOLS = tools()

# Closes the report measures the book against. Kept in step with agent_web.BENCHMARKS.
BENCHMARK_SYMBOLS = ["SPY", "IWN"]

# The states in which an order is still working. Same list portfolio_reconcile.py treats as
# open; kept in step with it deliberately. The fetch asks for the broker's "open" group,
# which covers these, and the planner filters by this list.
LIVE_STATES = ("new", "queued", "confirmed", "unconfirmed", "partially_filled")

# A page cap so a cursor that never ends cannot loop forever. The open book is ~25 orders.
MAX_ORDER_PAGES = 10

SYSTEM = (
    "You are a data fetcher. Call the named tool once with exactly the given arguments and "
    "reply with its JSON result verbatim -- no commentary, no summary, no markdown fence. "
    "Call no other tool. Do not interpret, filter or reformat the data."
)


class FetchError(Exception):
    """The fetch did not produce usable data. Nothing downstream should run."""


def extract_json(text: str) -> dict:
    """Pull the JSON object out of a headless reply.

    The system prompt asks for bare JSON, and a well-behaved run gives exactly that. This
    tolerates a markdown fence or a sentence around it because the alternative -- a failed
    run every time a model adds a word -- is worse than a forgiving parser. What it will
    not do is guess: anything that does not parse raises, and the caller refuses.
    """
    if not text or not text.strip():
        raise FetchError("empty reply")
    t = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if fenced:
        t = fenced.group(1).strip()
    start = t.find("{")
    if start == -1:
        raise FetchError("no JSON object in reply: %r" % text[:200])
    depth, in_str, esc = 0, False, False
    for i, ch in enumerate(t[start:], start):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(t[start:i + 1])
                except json.JSONDecodeError as e:
                    raise FetchError("reply did not parse as JSON: %s" % e)
    raise FetchError("unbalanced JSON in reply: %r" % text[:200])


def unwrap(payload: dict) -> dict:
    """Keep the API envelope's data, drop the tool's guide prose."""
    if "data" in payload:
        return {"data": payload["data"]}
    return {"data": payload}


# WHY EVERY CALL RETRIES. In headless mode the claude.ai connectors connect in the
# background, and a session can start before Robinhood has finished: measured on
# 2026-10-05, three identical sessions in a row saw the tools, saw the tools, and saw none.
# The model then answers in prose that the tool does not exist, which is not data. Retrying
# a read is harmless, so a reply with no JSON gets a fresh session after a pause.
CALL_ATTEMPTS = 4
CALL_RETRY_DELAY_S = 10.0


def call(tool: str, args: dict, *, claude: str = "claude", timeout: int = 180,
         attempts: int = CALL_ATTEMPTS, sleep=None) -> dict:
    import time
    sleep = sleep or time.sleep
    last = None
    for i in range(attempts):
        try:
            return _call_once(tool, args, claude=claude, timeout=timeout)
        except FetchError as e:
            last = e
            if i < attempts - 1:
                sleep(CALL_RETRY_DELAY_S)
    raise FetchError("%s after %d attempts: %s" % (tool, attempts, last))


# The analyst's long-lived token (AGENT_ANALYST_OAUTH_TOKEN) cannot reach claude.ai
# connectors, Robinhood among them; if it is ever exported under Claude's own name, a
# session here would lose the broker. Order and read sessions use the regular sign-in only.
def _broker_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
    # Make the session wait for the Robinhood connector before it starts. Without these, a
    # headless session often began before the claude.ai connector had loaded and answered
    # that the tool did not exist -- on 2026-10-20, 2 of 6 sessions in a quick A/B, and 12
    # in a row during that day's run; with them, 6 of 6 loaded, a few seconds slower each.
    # Undocumented Claude Code settings (2.1.289), so the retries stay as the backstop.
    for k, v in (("CLAUDE_CODE_MCP_CONNECTOR_PREWAIT_MS", "30000"),
                 ("CLAUDE_CODE_MCP_STARTUP_WAIT_MS", "30000"),
                 ("MCP_CONNECTION_NONBLOCKING", "false")):
        env[k] = v          # forced: a parent Claude session exports NONBLOCKING=true
    return env


def _call_once(tool: str, args: dict, *, claude: str = "claude", timeout: int = 180) -> dict:
    prompt = ("Call %s exactly once with these arguments:\n%s\nReply with the JSON result "
              "only." % (tool, json.dumps(args, indent=1, sort_keys=True)))
    cmd = [claude, "-p", prompt,
           "--restricted",
           "--permission-prompts", "none",
           "--allowedTools", tool,
           "--append-system-prompt", SYSTEM,
           "--output-format", "text"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       env=_broker_env())
    if p.returncode != 0:
        raise FetchError("%s exited %d: %s" % (tool, p.returncode, p.stderr.strip()[:300]))
    out = unwrap(extract_json(p.stdout))
    # 2026-10-19: a session without the Robinhood tools wrapped its apology as JSON,
    # {"data": {"error": "... isn't available in this session ..."}}, which passed as a
    # reply and failed later as "no orders list". An error and nothing else is no data:
    # raise, so call() gives it a fresh session like a reply with no JSON at all.
    d = out.get("data")
    if isinstance(d, dict) and set(d) == {"error"}:
        raise FetchError("%s answered with an error, not data: %s" % (tool, str(d["error"])[:200]))
    return out


def merge_orders(payloads: list) -> dict:
    """One orders payload from several state-filtered fetches, deduped by order id."""
    seen, out = set(), []
    for pl in payloads:
        for o in (pl.get("data") or {}).get("orders", []):
            if o.get("id") in seen:
                continue
            seen.add(o.get("id"))
            out.append(o)
    out.sort(key=lambda o: o.get("created_at") or "", reverse=True)
    return {"data": {"orders": out}}


# --- shape checks ---------------------------------------------------------------------------
# A fetch that returns the wrong shape must fail here, loudly. The failure mode being guarded
# against is an empty or partial payload read downstream as fact: no positions reads as "the
# book is empty", which closes every record in the state file on the next reconcile.

def check_positions(pl: dict, *, expect_min: int = 1) -> dict:
    pos = (pl.get("data") or {}).get("positions")
    if not isinstance(pos, list):
        raise FetchError("positions payload has no positions list")
    if len(pos) < expect_min:
        raise FetchError("positions payload holds %d positions, fewer than the %d expected; "
                         "refusing to let an empty read look like an empty book"
                         % (len(pos), expect_min))
    for p in pos:
        if "symbol" not in p or "quantity" not in p:
            raise FetchError("position row missing symbol or quantity: %r" % p)
    return pl


def check_orders(pl: dict) -> dict:
    orders = (pl.get("data") or {}).get("orders")
    if not isinstance(orders, list):
        raise FetchError("orders payload has no orders list")
    for o in orders:
        if "id" not in o or "symbol" not in o or "side" not in o:
            raise FetchError("order row missing id, symbol or side: %r" % o)
    return pl


def check_portfolio(pl: dict) -> dict:
    d = pl.get("data") or {}
    for k in ("total_value", "cash"):
        if k not in d:
            raise FetchError("portfolio payload missing %s" % k)
        try:
            float(d[k])
        except (TypeError, ValueError):
            raise FetchError("portfolio %s is not a number: %r" % (k, d[k]))
    return pl


FILLS_LOOKBACK_DAYS = 30        # matches agent_value.REBUY_COOLDOWN_DAYS


# WHY A WELL-FORMED REPLY IS ALSO RETRIED. The reply is JSON Claude re-types from the tool
# result, and now and then it re-types the wrong thing: on 2026-10-13 a positions call came
# back as {"data": {"account_number": ...}}, the request echoed instead of the result, and
# the run stopped. A payload that fails its shape check gets a fresh session, like one with
# no JSON at all. Every orders state is checked on its own: an echoed reply merged in with
# the rest would read as "no open orders in that state", and the planner would place a
# second exit beside the one it could not see.
SHAPE_ATTEMPTS = 3
SHAPE_RETRY_S = 20.0


def _checked(caller, tool: str, args: dict, check, sleep) -> dict:
    last = None
    for i in range(SHAPE_ATTEMPTS):
        try:
            return check(caller(tool, args))
        except FetchError as e:
            last = e
            if i < SHAPE_ATTEMPTS - 1:
                sleep(SHAPE_RETRY_S)
    raise last


def _paged(caller, tool: str, args: dict, sleep) -> dict:
    """Every page of an orders query, each shape-checked, merged by id.

    Raises if the cursor is still going after MAX_ORDER_PAGES: a list cut short would read
    as missing exits, which is the failure paging exists to prevent."""
    pages, cursor = [], None
    for _ in range(MAX_ORDER_PAGES):
        a = dict(args, cursor=cursor) if cursor else dict(args)
        pl = _checked(caller, tool, a, check_orders, sleep)
        pages.append(pl)
        cursor = (pl.get("data") or {}).get("next")
        if not cursor:
            return check_orders(merge_orders(pages))
    raise FetchError("%s still had more pages after %d; refusing a partial order list"
                     % (tool, MAX_ORDER_PAGES))


def fetch_all(account: str, *, caller=call, expect_min_positions: int = 1,
              tool_map: dict = None, today: str = None, sleep=None) -> dict:
    import time
    T, sleep = tool_map or TOOLS, sleep or time.sleep
    positions = _checked(caller, T["positions"], {"account_number": account},
                         lambda pl: check_positions(pl, expect_min=expect_min_positions), sleep)
    orders = _paged(caller, T["orders"], {"account_number": account, "state_group": "open"},
                    sleep)
    portfolio = _checked(caller, T["portfolio"], {"account_number": account}, check_portfolio,
                         sleep)
    # Filled orders over the cooldown window, so the planner knows what was SOLD recently
    # from the broker's own record. The state file cannot be trusted for this alone: NUTX
    # was bought and sold before it existed and is not in it.
    # Filtered by when the order last changed, not when it was placed: an exit is a GTC
    # order placed weeks before it fills. DDI's deal exit, placed before 11-14 and filled
    # 12-11, fell out of a created_at window on 12-14 and the name was bought back.
    since = ((datetime.date.fromisoformat(today) if today else datetime.date.today())
             - datetime.timedelta(days=FILLS_LOOKBACK_DAYS)).isoformat()
    closed = _paged(caller, T["orders"], {"account_number": account, "state_group": "closed",
                                          "updated_at_gte": since}, sleep)
    fills = {"data": {"orders": [o for o in closed["data"]["orders"]
                                 if o.get("state") == "filled"]}}
    out = {"positions": positions, "orders": orders, "portfolio": portfolio, "fills": fills}
    # Benchmarks are for the report only. A failed quote must not stop a run that has
    # everything it needs to decide, so it is the one call allowed to come back empty.
    try:
        out["benchmarks"] = caller(T["quotes"], {"symbols": BENCHMARK_SYMBOLS})
    except Exception as e:                  # noqa: BLE001 -- any failure here is cosmetic
        print("benchmarks: skipped (%s)" % e, file=sys.stderr)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Fetch broker state into JSON files. Read-only.")
    ap.add_argument("--account", required=True)
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--date", help="override the filename date stamp")
    ap.add_argument("--expect-min-positions", type=int, default=1,
                    help="refuse a positions payload smaller than this (0 to allow empty)")
    ap.add_argument("--mcp-prefix", default=MCP_PREFIX,
                    help="MCP tool prefix for the Robinhood connector in this session")
    a = ap.parse_args(argv)

    if os.path.exists(HALT_FILE):
        print("%s present: fetching nothing." % HALT_FILE, file=sys.stderr)
        return 2

    stamp = a.date or datetime.date.today().isoformat()
    os.makedirs(a.out_dir, exist_ok=True)
    try:
        # --date is a filename stamp and may carry a suffix ("2026-10-05-post" for the
        # post-trade refetch); only a bare date anchors the fills lookback.
        try:
            anchor = datetime.date.fromisoformat(a.date).isoformat() if a.date else None
        except ValueError:
            anchor = None
        got = fetch_all(a.account, expect_min_positions=a.expect_min_positions,
                        tool_map=tools(a.mcp_prefix), today=anchor)
    except FetchError as e:
        print("FETCH FAILED: %s" % e, file=sys.stderr)
        return 2

    for name, payload in got.items():
        path = os.path.join(a.out_dir, "%s_%s.json" % (name, stamp))
        with open(path, "w") as fh:
            json.dump(payload, fh, indent=1, sort_keys=True)
            fh.write("\n")
        print("%-10s %s" % (name, path))

    # Robinhood lists a 0-share row for every name with a buy still working; those are not
    # holdings, and counting them made 6 held + 4 pending buys read as "10 position(s)".
    n_pos = sum(1 for p in got["positions"]["data"]["positions"]
                if float(p.get("quantity") or 0) > 0)
    n_ord = len(got["orders"]["data"]["orders"])
    print("%d position(s), %d open order(s), account %s cash %s"
          % (n_pos, n_ord, got["portfolio"]["data"]["total_value"],
             got["portfolio"]["data"]["cash"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
