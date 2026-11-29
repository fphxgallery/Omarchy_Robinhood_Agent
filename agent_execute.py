#!/usr/bin/env python3
"""Place exactly what a plan names, or refuse. Dry run unless told otherwise.

WHY THIS IS A SEPARATE FILE. agent_value.py decides and cannot trade; this one trades and
does not decide. Keeping them apart is what makes the daily run auditable: the plan is a
file you can read before anything happens, and this module's entire job is to turn that
file into orders without adding, dropping or reinterpreting a single one.

HOW IT REACHES THE BROKER. Through `claude -p`, because the Robinhood connector is the
account's sanctioned agentic channel and nothing else here has credentials. The model is a
TRANSPORT, not a decision-maker: each invocation is handed one order's exact arguments and
an allowlist containing only the Robinhood tools, with `--restricted` removing the built-in
tools that run commands and `--permission-prompts none` denying anything that would prompt.
A model that decided to do something else would have no capability to do it.

WHY IT RE-VALIDATES WHAT THE PLANNER ALREADY CHECKED. Because the plan is a file, and files
are editable by anything between the two phases. Every check below is deliberately
duplicated from agent_value.py rather than shared with it: a validator that trusts the
producer is not a validator. The hash binds the items to the run that produced them; the
positions payload binds them to what the account actually holds.

WHAT IT WILL NOT DO, EVER:
  - place anything when `refusals` is non-empty, whatever the items say
  - buy a ticker the account does not hold unless the planner marked it a new position,
    and never more new positions than the broker shows free slots
  - buy a name that already has a buy working, which would double the position
  - place a SELL for anything other than the whole position, except a trim: a day sell of
    part of it, beside an exit on exactly the rest
  - send a day order for anything but a thesis-break sale or a trim, or either as GTC
  - exceed the order count or the per-order notional ceiling
  - run at all while HALT exists
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time

import agent_value as av

HALT_FILE = "HALT"
MAX_ORDERS = 10         # BUYS per run; see agent_value.MAX_ORDERS_PER_RUN (8 until 2026-11-12)
MAX_EXIT_ORDERS = 50    # sells and cancels per run; see agent_value.MAX_EXIT_ORDERS_PER_RUN
# Per-buy ceiling: a slot plus 20% headroom, the slot worked out here from the BROKER's account
# value, never the plan's, so a confused plan cannot raise its own limit. Never below the old
# fixed $600. It was a fixed $600 until 2026-11-11, set when a slot was ~$410; by then a slot
# was ~$563 and the next deposit would have refused every full-slot buy, and with it the run.
MAX_NOTIONAL = 600.0
NOTIONAL_SLOT_HEADROOM = 1.2


def notional_ceiling(account_value: float = None) -> float:
    if not account_value:
        return MAX_NOTIONAL
    slot = account_value * (1 - av.CASH_TARGET_PCT / 100.0) / av.SLOTS
    return max(MAX_NOTIONAL, round(slot * NOTIONAL_SLOT_HEADROOM, 2))
ALLOWED_ACTIONS = ("place_buy", "place_sell", "cancel")

MCP_PREFIX = os.environ.get("AGENT_MCP_PREFIX", "mcp__claude_ai_robinhood__")


def tools(prefix: str = None) -> dict:
    """The only tools the executor session may use.

    Named explicitly rather than by wildcard. The same session carries PayBox, which moves
    money and whose get_portfolio differs from Robinhood's only by connector name; anything
    pattern-matched would eventually reach it. An executor has no business being able to.
    """
    p = prefix or MCP_PREFIX
    return {
        "place_buy": p + "place_equity_order",
        "place_sell": p + "place_equity_order",
        "cancel": p + "cancel_equity_order",
        "review": p + "review_equity_order",
        "orders": p + "get_equity_orders",
    }


TOOLS = tools()

SYSTEM = (
    "You are an order executor. You will be given exactly one order's arguments. Call the "
    "named tool once with exactly those arguments, change nothing, add nothing, and place "
    "no other order. Then reply with the tool's JSON result and nothing else. If the tool "
    "returns an error, reply with that error verbatim. Never retry a failed order."
)


class Refused(Exception):
    """Validation failed. Nothing has been sent."""


def validate(plan: dict, positions: dict, orders: dict, account_number: str,
             *, today: str = None, account_value: float = None) -> list:
    """Return the items to execute, or raise Refused. Sends nothing."""
    today = today or datetime.date.today().isoformat()

    if plan.get("plan_version") != av.PLAN_VERSION:
        raise Refused("plan_version %r is not the %r this executor understands"
                      % (plan.get("plan_version"), av.PLAN_VERSION))
    if plan.get("refusals"):
        raise Refused("the plan carries %d refusal(s): %s"
                      % (len(plan["refusals"]), "; ".join(plan["refusals"])))
    if plan.get("generated_for") != today:
        raise Refused("plan is for %s, today is %s: refusing to place yesterday's orders"
                      % (plan.get("generated_for"), today))
    if av.plan_hash(plan) != plan.get("plan_hash"):
        raise Refused("plan_hash does not match the items; the plan was edited after it "
                      "was written")
    if not account_number:
        raise Refused("no account number given")

    ceiling = notional_ceiling(account_value)
    items = plan.get("items") or []
    n_buys = sum(1 for it in items if it.get("action") == "place_buy")
    if n_buys > MAX_ORDERS:
        raise Refused("%d buys, above the %d-buy ceiling" % (n_buys, MAX_ORDERS))
    if len(items) - n_buys > MAX_EXIT_ORDERS:
        raise Refused("%d sells and cancels, above the %d ceiling"
                      % (len(items) - n_buys, MAX_EXIT_ORDERS))

    open_sells = {o["id"] for lst in orders.values() for o in lst if o["side"] == "sell"}
    # Buys may be cancelled only for a held name: a resting top-up the planner withdraws
    # when a thesis gate or estimate cut appears (2026-11-18). A pending new position is
    # never cancelled by the plan.
    held_buys = {o["id"] for t, lst in orders.items() if t in positions
                 for o in lst if o["side"] == "buy"}
    # Slots in use, counted from the broker rather than the plan: held names, plus names not
    # yet held that already have a buy working. New positions in this plan must fit inside
    # what is left, however many the planner thinks it is filling.
    pending_new = {t for t, lst in orders.items()
                   if t not in positions and any(o["side"] == "buy" for o in lst)}
    free_slots = av.SLOTS - len(positions) - len(pending_new)
    new_in_plan = [it for it in items if it.get("new_position")]
    if len(new_in_plan) > max(0, free_slots):
        raise Refused("plan opens %d new position(s) but the broker shows %d free slot(s)"
                      % (len(new_in_plan), max(0, free_slots)))
    seen_refs = set()
    trims = {it.get("ticker"): it.get("shares") for it in items
             if it.get("action") == "place_sell" and it.get("reason") == "trim"}
    for it in items:
        act, tkr = it.get("action"), it.get("ticker")
        if act not in ALLOWED_ACTIONS:
            raise Refused("unknown action %r for %s" % (act, tkr))

        if act == "cancel":
            if it.get("order_id") not in open_sells | held_buys:
                raise Refused("%s cancel names order %s, which is not an open sell or a "
                              "held name's top-up at the broker" % (tkr, it.get("order_id")))
            continue

        ref = it.get("ref_id")
        if not ref:
            raise Refused("%s %s has no ref_id; a retry could double-place it" % (tkr, act))
        if ref in seen_refs:
            raise Refused("duplicate ref_id %s" % ref)
        seen_refs.add(ref)

        shares, price = it.get("shares"), it.get("limit_price")
        if not isinstance(shares, (int, float)) or shares <= 0 or shares != int(shares):
            raise Refused("%s %s has non-whole share count %r" % (tkr, act, shares))
        if not isinstance(price, (int, float)) or price <= 0:
            raise Refused("%s %s has invalid limit price %r" % (tkr, act, price))
        # The notional ceiling guards CASH SPENT, so it applies to buys only. An exit's
        # notional is the position's value at fair price, which is deliberately well above
        # one slot -- HRTG's 11 shares exit at 712.80 against a 410 slot -- and capping it
        # would refuse every healthy exit in the book. What constrains a sell is the
        # whole-position check below, which no ceiling improves on.
        if act == "place_buy" and shares * price > ceiling:
            raise Refused("%s %s is %.2f, above the %.2f per-order ceiling"
                          % (tkr, act, shares * price, ceiling))
        # GTC everywhere except two places: a thesis-break sale and a trim are DAY orders on
        # purpose, so an unfilled one expires and the next run prices it off that day's
        # close instead of a stale limit sitting under the market for weeks.
        tif = it.get("time_in_force")
        is_day = act == "place_sell" and it.get("reason") in ("thesis_break", "trim")
        if tif != ("gfd" if is_day else "gtc"):
            raise Refused("%s %s is %s; expected %s" % (tkr, act, tif,
                                                        "gfd" if is_day else "gtc"))

        held = positions.get(tkr)
        if act == "place_buy":
            # A buy in a name not held is allowed only when the planner marked it as a new
            # position for an empty slot. An unmarked one means the plan is confused about
            # what the account holds, and buying into that confusion is how a book ends up
            # with a ninth name.
            if not held and not it.get("new_position"):
                raise Refused("%s buy is for a ticker the account does not hold and is not "
                              "marked as a new position" % tkr)
            if held and it.get("new_position"):
                raise Refused("%s is marked as a new position but is already held" % tkr)
            if tkr in pending_new:
                raise Refused("%s already has a buy working; a second would double the "
                              "position" % tkr)
        else:
            if not held:
                raise Refused("%s sell is for a ticker the account does not hold" % tkr)
            if it.get("reason") == "trim":
                if not any(o.get("action") == "place_sell" and o.get("ticker") == tkr
                           and o.get("reason") != "trim" for o in items):
                    raise Refused("%s trim has no exit beside it" % tkr)
                if shares >= held["shares"]:
                    raise Refused("%s trim is %g shares of %g; a trim leaves a position"
                                  % (tkr, shares, held["shares"]))
                continue
            expected = held["shares"] - (trims.get(tkr) or 0)
            if abs(expected - shares) > 1e-9:
                raise Refused("%s sell is %g shares but should be %g of the %g held; exits "
                              "cover the whole position, less any trim beside them"
                              % (tkr, shares, expected, held["shares"]))
    return items


def tool_args(item: dict, account_number: str) -> dict:
    if item["action"] == "cancel":
        return {"account_number": account_number, "order_id": item["order_id"]}
    return {
        "account_number": account_number,
        "symbol": item["ticker"],
        "side": "buy" if item["action"] == "place_buy" else "sell",
        "type": "limit",
        "quantity": str(int(item["shares"])),
        "limit_price": "%.2f" % item["limit_price"],
        # From the item, never a literal: a thesis-break sale is a day order, and sending
        # it as GTC would leave a below-market limit working for weeks.
        "time_in_force": item.get("time_in_force", "gtc"),
        "ref_id": item["ref_id"],
    }


def describe(item: dict, account_number: str, tool_map: dict = None) -> str:
    return "%s  ->  %s %s" % (
        item["action"].upper().ljust(10), (tool_map or TOOLS)[item["action"]],
        json.dumps(tool_args(item, account_number), sort_keys=True))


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


def execute_one(item: dict, account_number: str, *, claude: str = "claude",
                timeout: int = 180, tool_map: dict = None) -> dict:
    """Send one order through a restricted headless session. Live only."""
    args = tool_args(item, account_number)
    tool = (tool_map or TOOLS)[item["action"]]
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
    return {"ref_id": item.get("ref_id") or item.get("order_id"),
            "ticker": item["ticker"], "action": item["action"],
            "returncode": p.returncode,
            "stdout": p.stdout.strip()[:4000], "stderr": p.stderr.strip()[:2000]}


# --- confirming what was sent ------------------------------------------------------------------
# WHY THE EXECUTOR CHECKS ITS OWN WORK. execute_one hands an order to a headless session and
# records whatever text comes back. A timed-out call, a reply the model garbled, and a broker
# rejection all return text, and none of them is an order. So nothing is believed until the
# broker lists it: every placed order is looked up by its ref_id, every cancel by its order
# id, and anything that cannot be found -- or is found in the wrong state -- fails the run.

# An order that is working or done. "unconfirmed" is a normal moment-after-placement state.
ACCEPTED_STATES = ("new", "queued", "confirmed", "unconfirmed", "partially_filled",
                   "filled")
# A cancel that has landed or is landing. pending_cancelled is the broker's in-flight state.
CANCELLED_STATES = ("cancelled", "partially_filled_rest_cancelled")

VERIFY_TRIES = 6
VERIFY_DELAY_S = 5.0
EXIT_UNVERIFIED = 3            # distinct from 2 (refused): something WAS sent and is unproven
SEND_ATTEMPTS = 3


def _rejection(result: dict) -> str:
    """The broker's refusal, when the reply is an error message rather than an order."""
    out = ((result or {}).get("stdout") or "").strip()
    if not out or '"order"' in out or '"id"' in out:
        return ""
    low = out.lower()
    if any(k in low for k in ("must be", "invalid", "rejected", "not allowed", "error",
                              "insufficient", "denied")):
        return out.splitlines()[0][:200]
    return ""


def _resendable(problem: str) -> bool:
    return problem.startswith("not found") or problem.startswith("could not ask") \
        or problem.startswith("still ")


def same_order(item: dict, o: dict, since: str = None) -> bool:
    """Is broker order `o` the one `item` placed, judged by what it is rather than its ref?

    Since 2026-10-14 the broker keeps its own ref_id on an order instead of the one sent
    (sent cdd61431-..., listed 01a13c52-...) while still refusing the sent one as used
    (409 "Reference ID must be unique"). So a placed order is also recognised by symbol,
    side, quantity, limit price and an agent placement after the run began.
    """
    want_side = "buy" if item["action"] == "place_buy" else "sell"
    try:
        return (o.get("symbol") == item["ticker"] and o.get("side") == want_side
                and abs(float(o.get("quantity") or 0) - float(item["shares"])) < 1e-9
                and o.get("price") is not None
                and abs(float(o["price"]) - item["limit_price"]) <= 0.005
                and (o.get("placed_agent") == "agentic" or o.get("agent_initiated"))
                and (since is None or (o.get("created_at") or "") >= since))
    except (TypeError, ValueError):
        return False


def check_placed(item: dict, orders: list, since: str = None):
    """None if the broker lists this order as sent; otherwise what is wrong with it."""
    o = next((o for o in orders if o.get("ref_id") == item["ref_id"]), None)
    if o is None:
        o = next((o for o in orders if same_order(item, o, since)), None)
    if o is None:
        return "not found at the broker"
    state = o.get("state")
    if state not in ACCEPTED_STATES:
        return "broker shows it %s" % state
    want_side = "buy" if item["action"] == "place_buy" else "sell"
    wrong = []
    if o.get("symbol") != item["ticker"]:
        wrong.append("symbol %s" % o.get("symbol"))
    if o.get("side") != want_side:
        wrong.append("side %s" % o.get("side"))
    if abs(float(o.get("quantity") or 0) - float(item["shares"])) > 1e-9:
        wrong.append("quantity %s" % o.get("quantity"))
    if o.get("price") is not None and abs(float(o["price"]) - item["limit_price"]) > 0.005:
        wrong.append("price %s" % o.get("price"))
    if wrong:
        return "broker order %s differs from the plan: %s" % (o.get("id"), ", ".join(wrong))
    return None


def check_cancelled(item: dict, order):
    """None once the cancel has landed; otherwise what the order is doing instead."""
    if not order:
        return "order %s not found at the broker" % item["order_id"]
    state = order.get("state")
    if state in CANCELLED_STATES:
        return None
    if state == "filled":
        # A fill raced the cancel: the shares are sold. Placing the replacement would try
        # to sell shares the account no longer holds.
        return "filled before the cancel landed"
    return "still %s" % state


def poll(check, *, tries=VERIFY_TRIES, delay=VERIFY_DELAY_S, sleep=time.sleep):
    """Run check() until it returns None or tries run out; return the last problem."""
    problem = "never checked"
    for i in range(tries):
        try:
            problem = check()
        except Exception as e:           # a failed lookup is unproven, not proven
            problem = "could not ask the broker: %s" % e
        if problem is None:
            return None
        if i < tries - 1:
            sleep(delay)
    return problem


def broker_lookups(account: str, tool_map: dict):
    """The two read-only lookups verification needs, through the same restricted path."""
    import agent_fetch as af
    since = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()

    def recent():
        pl = af.call(tool_map["orders"], {"account_number": account,
                                          "created_at_gte": since})
        return (pl.get("data") or {}).get("orders", [])

    def one(order_id):
        pl = af.call(tool_map["orders"], {"account_number": account, "order_id": order_id})
        found = (pl.get("data") or {}).get("orders", [])
        return found[0] if found else None

    return recent, one


def run_live(items: list, account: str, *, tool_map: dict, place=None, recent=None,
             one=None, sleep=time.sleep, log=print) -> tuple:
    """Send each item, proving each one before the next. Returns (results, problems).

    Order matters and is enforced: a cancel must be confirmed before anything after it is
    sent, because a reprice's new sell needs the shares the cancelled order was holding.
    Sending it early is not a race the broker forgives -- it rejects the sell outright.
    The first unproven item stops the run; nothing after it is sent.
    """
    place = place or (lambda it: execute_one(it, account, tool_map=tool_map))
    if recent is None or one is None:
        r_, o_ = broker_lookups(account, tool_map)
        recent, one = recent or r_, one or o_

    # Orders placed from here on; a field match must be at least this new. A minute of
    # slack covers clock skew between this host and the broker.
    since = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
    results, problems = [], []
    for it in items:
        # Re-sending is safe and sometimes necessary. Safe, because the broker deduplicates
        # an order by ref_id and a cancel of a cancelled order is a no-op. Necessary,
        # because a headless session can start before the Robinhood connector has, answer
        # that the tool does not exist, and send nothing -- which verification then reports
        # as "not found". One missing connector is a transient; three in a row is a failure.
        r, problem = {}, None
        for attempt in range(SEND_ATTEMPTS):
            r = place(it)
            rejected = _rejection(r)
            if rejected and it["action"] != "cancel":
                # The broker said no in words (2026-10-14: "ref_id must be a UUID").
                # Re-sending the same order gets the same answer; say so plainly.
                # One look at the broker first, in case the words were not the whole story.
                problem = None if check_placed(it, recent(), since) is None else \
                    "broker rejected it: " + rejected
                log("  sent %s %s -- %s" % (it["action"], it["ticker"],
                                            "REJECTED: " + rejected if problem else
                                            "reply read like an error, but the order is there"))
                break
            log("  sent %s %s%s" % (it["action"], it["ticker"],
                                    " (attempt %d)" % (attempt + 1) if attempt else ""))
            if it["action"] == "cancel":
                problem = poll(lambda: check_cancelled(it, one(it["order_id"])), sleep=sleep)
            else:
                problem = poll(lambda: check_placed(it, recent(), since), sleep=sleep)
            # Only an order that is simply absent is worth sending again. A rejection, a
            # mismatch or a fill that raced a cancel is an answer, and re-sending it would
            # be arguing with the broker.
            if problem is None or not _resendable(problem):
                break
        results.append(r)
        r["verified"] = problem is None
        if problem:
            problems.append({"ticker": it["ticker"], "action": it["action"],
                             "ref": it.get("ref_id") or it.get("order_id"),
                             "problem": problem})
            log("  UNVERIFIED %s %s: %s" % (it["action"], it["ticker"], problem))
            break
        log("  confirmed at broker: %s %s" % (it["action"], it["ticker"]))
    return results, problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Execute a plan, or explain why it will not be.")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--positions", required=True)
    ap.add_argument("--orders", required=True)
    ap.add_argument("--account", required=True)
    ap.add_argument("--portfolio", help="broker portfolio payload: sets the per-buy ceiling "
                                        "from the account value (else the fixed $600)")
    ap.add_argument("--results-out")
    ap.add_argument("--today", help="override today, for tests")
    ap.add_argument("--execute", action="store_true",
                    help="actually place orders (requires --yes-live)")
    ap.add_argument("--yes-live", action="store_true",
                    help="second switch; both are required before anything is sent")
    ap.add_argument("--mcp-prefix", default=MCP_PREFIX,
                    help="MCP tool prefix for the Robinhood connector in this session")
    a = ap.parse_args(argv)

    if os.path.exists(HALT_FILE):
        print("%s present: executing nothing." % HALT_FILE, file=sys.stderr)
        return 2

    with open(a.plan) as fh:
        plan = json.load(fh)
    with open(a.positions) as fh:
        positions = av.positions_from(json.load(fh))
    with open(a.orders) as fh:
        orders = av.open_orders_from(json.load(fh))

    try:
        acct_value = None
        if a.portfolio and os.path.exists(a.portfolio):
            with open(a.portfolio) as fh:
                acct_value = av.account_from(json.load(fh))["total_value"]
        items = validate(plan, positions, orders, a.account, today=a.today,
                         account_value=acct_value)
    except Refused as e:
        print("REFUSED: %s" % e, file=sys.stderr)
        return 2

    live = a.execute and a.yes_live
    if a.execute and not a.yes_live:
        print("--execute given without --yes-live: staying in dry run.", file=sys.stderr)

    print("plan %s  snapshot %s  %d item(s)  %s"
          % (plan["generated_for"], plan["snapshot"], len(items),
             "LIVE" if live else "DRY RUN -- nothing is sent"))
    T = tools(a.mcp_prefix)
    for it in items:
        print("  " + describe(it, a.account, T))

    results, problems = [], []
    if live:
        results, problems = run_live(items, a.account, tool_map=T)

    if a.results_out:
        with open(a.results_out, "w") as fh:
            json.dump({"plan_hash": plan["plan_hash"], "mode": "live" if live else "dry_run",
                       "ran_at": datetime.datetime.now().isoformat(timespec="seconds"),
                       "items": items, "results": results, "unverified": problems,
                       "not_sent": [it for it in items[len(results):]] if live else []},
                      fh, indent=1, sort_keys=True)
            fh.write("\n")

    if problems:
        print("", file=sys.stderr)
        print("VERIFICATION FAILED -- the broker does not show what was sent:",
              file=sys.stderr)
        for p in problems:
            print("  %s %s (%s): %s" % (p["action"], p["ticker"], p["ref"], p["problem"]),
                  file=sys.stderr)
        unsent = len(items) - len(results)
        if unsent:
            print("  %d later item(s) were NOT sent." % unsent, file=sys.stderr)
        print("Check the account by hand before the next run.", file=sys.stderr)
        return EXIT_UNVERIFIED
    return 0


if __name__ == "__main__":
    sys.exit(main())
