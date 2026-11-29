#!/usr/bin/env python3
"""Rebuild state_value.json from what the broker actually holds.

WHY THIS EXISTS. state_value.json is a record of INTENT: what was bought, why, how much
of a target tranche was deployed, which order filled it. Nothing in this repo ever checked
that record against reality. It was written when an order filled and never looked at again,
so the first fill of any exit order makes it silently wrong -- it goes on describing six
positions when the account holds five, and the next run reasons from a holding that no
longer exists. A stale state file does not announce itself.

WHO IS THE AUTHORITY FOR WHAT. This is the whole design, and getting it backwards would
destroy the thing worth keeping:

  The BROKER is the authority for FACTS -- which tickers are held, how many shares, at what
  average cost. These are observable, they change without asking this repo, and the local
  file has no business disagreeing with them.

  The STATE FILE is the authority for INTENT -- strategy, source, target_total, first_run,
  the notes explaining why a name was bought outside the screen. The broker has never heard
  of any of it. Reconciling must not overwrite intent with facts it cannot supply.

So a reconcile merges: facts replace facts, intent is preserved untouched, and anything
that cannot be derived from either is left alone rather than guessed at.

WHAT IT REFUSES TO DO. It does not delete. A position closed at the broker keeps its record
with status "closed" and shares 0, because the note explaining why it was bought is the
part with lasting value and a delete would take it. It does not invent intent for a
position the state file has never seen: an unknown holding is recorded with status
"untracked" and a null target_total, never assigned a strategy it was not bought under.
It does not place, cancel, or modify a single order.

INPUT. Positions and orders come in as JSON files in the shape the Robinhood API returns
them, rather than being fetched here. That keeps this module offline, testable against
fixtures, and incapable of trading by construction -- it has no broker credentials and no
network call at all.
"""

import argparse
import datetime
import json
import os
import shutil
import sys
from typing import Optional

STATE_PATH = "state_value.json"

# Fields the broker can speak to. Everything else in a record is intent and is preserved
# verbatim. Listed explicitly so that adding a field to the state file does not silently
# become something reconcile believes it owns.
BROKER_OWNED = ("shares", "avg_price", "deployed", "status")

# Fields describing an open exit order, refreshed from the orders feed when one is given
# and cleared when the order is gone. Clearing matters: a filled or cancelled order that
# stays recorded is exactly the stale claim this module exists to remove.
PENDING_FIELDS = ("pending_order_id", "pending_price", "pending_shares", "pending_side")


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return datetime.date.today().isoformat()


def load_json(path: str) -> dict:
    with open(path) as fh:
        return json.load(fh)


def _positions_from(payload) -> dict:
    """{ticker: {"shares": int, "avg_price": float}} from a get_equity_positions payload.

    Accepts the full API envelope, the bare {"positions": [...]} it wraps, or a plain list,
    because which of the three ends up in a file depends on how it was saved and guessing
    wrong would look like an empty account -- which reconcile would read as "everything
    closed". An empty result is therefore never inferred from a shape mismatch.
    """
    if isinstance(payload, dict):
        inner = payload.get("data", payload)
        # No default. A missing key must raise, not resolve to an empty list: an empty
        # list is a LIQUIDATED ACCOUNT, and reconcile acts on that by closing every
        # position. An unreadable file and a flat account must never look alike here.
        rows = inner.get("positions") if isinstance(inner, dict) else None
    else:
        rows = payload
    if not isinstance(rows, list):
        raise ValueError(
            "Could not find a positions list in that file. Expected the get_equity_positions "
            "payload, its data.positions list, or a bare list of position rows."
        )
    out = {}
    for r in rows:
        sym = r.get("symbol")
        if not sym:
            continue
        qty = float(r.get("quantity") or 0)
        if qty <= 0:
            continue                      # a zero row is a closed position, not a holding
        avg = r.get("average_buy_price")
        out[sym] = {
            "shares": int(qty) if float(qty).is_integer() else qty,
            "avg_price": round(float(avg), 4) if avg not in (None, "") else None,
        }
    return out


def _open_orders_from(payload) -> dict:
    """{ticker: {order id, price, shares, side}} for orders still working at the broker.

    BOTH SIDES, and that is a correction rather than a nicety. This read sells only at
    first, on the assumption that a pending order against a held position must be an exit.
    It is not: AT was held with an open GTC BUY at 25.64, the second leg of a half-built
    position, recorded in the state file under exactly these fields. Ignoring buys did not
    merely miss it -- because a vanished order is cleared, reconcile ERASED a live order id
    from the file it was meant to make more accurate. Found by diffing the first real run
    against its backup.

    One order per ticker fits the flat schema. When a ticker somehow has both sides
    working, the sell wins: an unrecorded exit is the more consequential of the two to
    lose track of.
    """
    if payload is None:
        return {}
    if isinstance(payload, dict):
        rows = payload.get("data", payload).get("orders", [])
    else:
        rows = payload
    live = ("new", "queued", "confirmed", "unconfirmed", "partially_filled")
    out = {}
    for o in rows or []:
        if o.get("side") not in ("buy", "sell") or o.get("state") not in live:
            continue
        sym = o.get("symbol")
        if not sym:
            continue
        if sym in out and out[sym]["pending_side"] == "sell":
            continue
        out[sym] = {
            "pending_order_id": o.get("id"),
            "pending_price": float(o["price"]) if o.get("price") else None,
            "pending_shares": float(o.get("quantity") or 0),
            "pending_side": o.get("side"),
        }
    return out


# The old name, kept because losing an open order is worse than an extra alias.
_open_sells_from = _open_orders_from


def reconcile(state: dict, positions: dict, open_sells: Optional[dict] = None) -> dict:
    """Return {"state": new_state, "closed": [], "opened": [], "drifted": [], "clean": []}.

    Pure: takes dicts, returns dicts, touches no file and no network. Every difference it
    finds is reported, including the ones it then fixes, because a reconcile that quietly
    corrects a discrepancy teaches you nothing about why the file drifted.
    """
    open_sells = open_sells or {}
    new = json.loads(json.dumps(state))          # deep copy; never mutate the caller's dict
    closed, opened, drifted, clean = [], [], [], []

    for tkr, rec in new.items():
        held = positions.get(tkr)
        was_shares = rec.get("shares")
        was_avg = rec.get("avg_price")

        if held is None:
            if rec.get("status") == "closed":
                clean.append(tkr)
                continue
            # A pending entry is a new position the agent chose and ordered but that has not
            # filled -- the normal state of an after-close buy until the next open. While its
            # buy is still working it is kept exactly as it is; closing it here would erase
            # the intent (target, reason) the agent recorded at the moment it chose the name.
            pend = open_sells.get(tkr)
            if rec.get("status") == "pending" and pend and pend.get("pending_side") == "buy":
                for f in PENDING_FIELDS:
                    rec.pop(f, None)
                rec.update(pend)
                clean.append(tkr)
                continue
            # Kept, not deleted. The note is the part worth having.
            rec["status"] = "closed"
            rec["shares"] = 0
            rec["deployed"] = 0.0
            rec["remaining"] = rec.get("target_total")
            rec["closed_on"] = _today()
            rec["note"] = ((rec.get("note") or "") + " | Reconciled " + _now() +
                           ": no longer held at the broker (was " + str(was_shares) +
                           " shares). Record kept, position closed.").strip(" |")
            for f in PENDING_FIELDS:
                rec.pop(f, None)
            closed.append({"ticker": tkr, "was_shares": was_shares, "was_avg": was_avg})
            continue

        changed = {}
        if was_shares != held["shares"]:
            changed["shares"] = (was_shares, held["shares"])
        if held["avg_price"] is not None and was_avg is not None:
            # Sub-cent disagreement is NOT drift, and the broker does not win it.
            # get_equity_positions reports average_buy_price rounded to the cent, while
            # the state file records the actual execution price -- PAA filled at 24.7499
            # and reads back as 24.750000. Taking the broker's number there would report
            # five false drifts on a perfectly synchronised file and quietly round away
            # the more precise figure. The broker is the authority on WHICH positions
            # exist and HOW MANY shares; on price it is the authority only when the two
            # disagree by more than the rounding it applies.
            if abs(float(was_avg) - held["avg_price"]) >= 0.01:
                changed["avg_price"] = (was_avg, held["avg_price"])

        rec["shares"] = held["shares"]
        if held["avg_price"] is not None and ("avg_price" in changed or was_avg is None):
            rec["avg_price"] = held["avg_price"]
        if rec.get("avg_price") is not None:
            rec["deployed"] = round(rec["shares"] * float(rec["avg_price"]), 2)
            if rec.get("target_total") is not None:
                # Never negative: overshooting a target is a deployed position, not a
                # negative obligation to buy more.
                rec["remaining"] = max(0.0, round(float(rec["target_total"]) -
                                                  rec["deployed"], 2))
        if rec.get("status") == "closed":
            rec.pop("closed_on", None)
            rec["status"] = "partial"
            changed["status"] = ("closed", "partial")
        elif rec.get("status") == "pending":
            # The new position filled. From here it is an ordinary holding with a target, so
            # it gets an exit and is eligible for top-ups like any other.
            rec["status"] = "partial"
            rec["filled_on"] = rec.get("filled_on") or _today()
            changed["status"] = ("pending", "partial")

        pend = open_sells.get(tkr)
        for f in PENDING_FIELDS:
            rec.pop(f, None)
        if pend:
            rec.update(pend)

        (drifted if changed else clean).append(
            {"ticker": tkr, "changed": changed} if changed else tkr)

    for tkr, held in positions.items():
        if tkr in new:
            continue
        # Untracked, deliberately. Assigning a strategy here would be inventing the one
        # fact this module has no source for.
        rec = {
            "ticker": tkr,
            "strategy": None,
            "source": "broker_reconcile",
            "status": "untracked",
            "shares": held["shares"],
            "avg_price": held["avg_price"],
            "target_total": None,
            "deployed": round(held["shares"] * float(held["avg_price"]), 2)
                        if held["avg_price"] is not None else None,
            "remaining": None,
            "first_seen": _today(),
            "note": "Found at the broker on " + _today() + " with no record in this file. "
                    "Strategy and target are unknown and are NOT guessed; set them by hand "
                    "if this position belongs to a strategy.",
        }
        rec.update(open_sells.get(tkr) or {})
        new[tkr] = rec
        opened.append({"ticker": tkr, "shares": held["shares"],
                       "avg_price": held["avg_price"]})

    return {"state": new, "closed": closed, "opened": opened,
            "drifted": drifted, "clean": clean}


def report(res: dict, applied: bool) -> str:
    out = []
    n = len(res["state"])
    out.append("state_value.json  %d records  %s" % (
        n, "WRITTEN" if applied else "DRY RUN -- nothing was written."))
    out.append("")
    if res["closed"]:
        out.append("CLOSED at the broker (record kept, status -> closed):")
        for c in res["closed"]:
            out.append("  %-6s was %s shares @ %s" % (
                c["ticker"], c["was_shares"], c["was_avg"]))
        out.append("")
    if res["opened"]:
        out.append("HELD but absent from this file (recorded as untracked):")
        for o in res["opened"]:
            out.append("  %-6s %s shares @ %s   strategy unknown, not guessed" % (
                o["ticker"], o["shares"], o["avg_price"]))
        out.append("")
    if res["drifted"]:
        out.append("DRIFTED (broker wins on facts):")
        for d in res["drifted"]:
            for f, (was, now) in d["changed"].items():
                out.append("  %-6s %-10s %s -> %s" % (d["ticker"], f, was, now))
        out.append("")
    pend = [(t, r) for t, r in sorted(res["state"].items()) if r.get("pending_order_id")]
    if pend:
        # Surfaced even when nothing drifted: an open exit order is the single most likely
        # reason this file is about to go stale, and "in agreement" should not hide it.
        out.append("OPEN ORDERS working at the broker:")
        for t, r in pend:
            out.append("  %-6s %-4s %s shares @ %s   %s" % (
                t, (r.get("pending_side") or "?").upper(), r.get("pending_shares"),
                r.get("pending_price"), r.get("pending_order_id")))
        out.append("")
    if not (res["closed"] or res["opened"] or res["drifted"]):
        out.append("IN AGREEMENT. Every record matches the broker.")
        out.append("")
    out.append("unchanged: %d" % len(res["clean"]))
    return "\n".join(out)


# State backups (2026-11-13): every run leaves one, and nothing reads them back -- they are
# for a human undoing a bad write. Keep every backup from the last BACKUP_DAILY_DAYS, then
# the newest of each ISO week up to BACKUP_WEEKLY_DAYS, then the newest of each month.
BACKUP_DAILY_DAYS = 14
BACKUP_WEEKLY_DAYS = 90


def prune_backups(path: str, today: Optional[datetime.date] = None) -> list:
    """Delete the state backups the schedule above does not keep; returns what went.
    The two kinds (.bak- from reconcile, .bak-intent- from the executor) are pruned
    separately. Never raises: pruning must not fail the write it follows."""
    import re
    today = today or datetime.date.today()
    d, base = os.path.split(os.path.abspath(path))
    removed = []
    try:
        names = os.listdir(d)
    except OSError:
        return removed
    for kind in (".bak-", ".bak-intent-"):
        pat = re.compile(re.escape(base + kind) + r"(\d{8})-(\d{6})$")
        found = []
        for n in names:
            m = pat.match(n)
            if m:
                try:
                    found.append((datetime.datetime.strptime(m.group(1), "%Y%m%d").date(),
                                  m.group(2), n))
                except ValueError:
                    continue
        kept_bucket = set()
        for day, hms, n in sorted(found, reverse=True):      # newest first
            age = (today - day).days
            if age < BACKUP_DAILY_DAYS:
                continue
            bucket = (("w",) + tuple(day.isocalendar()[:2]) if age < BACKUP_WEEKLY_DAYS
                      else ("m", day.year, day.month))
            if bucket in kept_bucket:
                try:
                    os.remove(os.path.join(d, n))
                    removed.append(n)
                except OSError:
                    pass
            else:
                kept_bucket.add(bucket)
    return removed


def save_state(state: dict, path: str = STATE_PATH) -> Optional[str]:
    """Write atomically, after backing up whatever is there now."""
    backup = None
    if os.path.exists(path):
        backup = path + ".bak-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, backup)
        prune_backups(path)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return backup


def _main(argv) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--positions", required=True,
                   help="JSON file of get_equity_positions output")
    p.add_argument("--orders", help="JSON file of get_equity_orders output, to record "
                                    "open orders against each position")
    p.add_argument("--state", default=STATE_PATH)
    p.add_argument("--apply", action="store_true",
                   help="write the file; without this it is a dry run")
    a = p.parse_args(argv)

    state = load_json(a.state) if os.path.exists(a.state) else {}
    positions = _positions_from(load_json(a.positions))
    sells = _open_orders_from(load_json(a.orders)) if a.orders else {}

    if not positions and state:
        # An empty positions file and a non-empty state file would close every position at
        # once. That is either a genuinely liquidated account or a bad export, and the two
        # look identical from here, so it stops and asks rather than guessing.
        print("REFUSING: the positions file lists no holdings while state_value.json has "
              + str(len(state)) + " records. That would close every position at once. If "
              "the account really is flat, pass --state /dev/null to start clean; "
              "otherwise check the export.", file=sys.stderr)
        return 2

    res = reconcile(state, positions, sells)
    backup = save_state(res["state"], a.state) if a.apply else None
    print(report(res, a.apply))
    if backup:
        print("backup: " + backup)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
