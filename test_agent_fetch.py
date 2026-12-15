#!/usr/bin/env python3
"""Tests for agent_fetch: the parser is forgiving, the shape checks are not.

The dangerous failure here is a payload that looks fine and is wrong -- an empty positions
list reads downstream as "the book is empty", and the next reconcile closes every record in
the state file. So the checks that refuse are tested harder than the ones that accept.
"""

import os
import unittest

import agent_fetch as af


class TestExtractJson(unittest.TestCase):
    def test_bare_json(self):
        self.assertEqual(af.extract_json('{"a": 1}'), {"a": 1})

    def test_fenced_json(self):
        self.assertEqual(af.extract_json('```json\n{"a": 1}\n```'), {"a": 1})

    def test_prose_around_json(self):
        self.assertEqual(af.extract_json('Here you go:\n{"a": 1}\nHope that helps.'),
                         {"a": 1})

    def test_nested_braces_and_strings(self):
        raw = '{"data": {"orders": [{"id": "x}y", "note": "a \\" quote"}]}}'
        self.assertEqual(af.extract_json(raw)["data"]["orders"][0]["id"], "x}y")

    def test_empty_reply_raises(self):
        with self.assertRaises(af.FetchError):
            af.extract_json("   ")

    def test_no_json_raises(self):
        with self.assertRaises(af.FetchError):
            af.extract_json("I could not reach the broker.")

    def test_truncated_json_raises(self):
        with self.assertRaises(af.FetchError):
            af.extract_json('{"data": {"positions": [')


class TestUnwrap(unittest.TestCase):
    def test_guide_prose_is_dropped(self):
        got = af.unwrap({"data": {"positions": []}, "guide": "lots of advice"})
        self.assertEqual(got, {"data": {"positions": []}})

    def test_bare_body_is_wrapped(self):
        self.assertEqual(af.unwrap({"positions": []}), {"data": {"positions": []}})


class TestMergeOrders(unittest.TestCase):
    def _o(self, oid, created="2026-09-15T17:00:00Z"):
        return {"id": oid, "symbol": "ABC", "side": "sell", "created_at": created}

    def test_dedupes_by_id_across_states(self):
        merged = af.merge_orders([{"data": {"orders": [self._o("a"), self._o("b")]}},
                                  {"data": {"orders": [self._o("b"), self._o("c")]}}])
        self.assertEqual([o["id"] for o in merged["data"]["orders"]], ["a", "b", "c"])

    def test_newest_first(self):
        merged = af.merge_orders([{"data": {"orders": [
            self._o("old", "2026-09-01T00:00:00Z"),
            self._o("new", "2026-10-01T00:00:00Z")]}}])
        self.assertEqual(merged["data"]["orders"][0]["id"], "new")

    def test_empty_states_merge_to_empty(self):
        self.assertEqual(af.merge_orders([{"data": {"orders": []}}] * 5),
                         {"data": {"orders": []}})


class TestShapeChecks(unittest.TestCase):
    def test_empty_positions_is_refused_by_default(self):
        with self.assertRaises(af.FetchError) as c:
            af.check_positions({"data": {"positions": []}})
        self.assertIn("empty book", str(c.exception))

    def test_empty_positions_allowed_when_asked_for(self):
        af.check_positions({"data": {"positions": []}}, expect_min=0)

    def test_missing_positions_list(self):
        with self.assertRaises(af.FetchError):
            af.check_positions({"data": {}})

    def test_position_row_missing_quantity(self):
        with self.assertRaises(af.FetchError):
            af.check_positions({"data": {"positions": [{"symbol": "ABC"}]}})

    def test_orders_may_legitimately_be_empty(self):
        af.check_orders({"data": {"orders": []}})

    def test_order_row_missing_side(self):
        with self.assertRaises(af.FetchError):
            af.check_orders({"data": {"orders": [{"id": "a", "symbol": "ABC"}]}})

    def test_portfolio_needs_numbers(self):
        af.check_portfolio({"data": {"total_value": "3281.50", "cash": "426.50"}})
        with self.assertRaises(af.FetchError):
            af.check_portfolio({"data": {"total_value": "3281.50"}})
        with self.assertRaises(af.FetchError):
            af.check_portfolio({"data": {"total_value": "n/a", "cash": "426.50"}})


class TestFetchAll(unittest.TestCase):
    def _caller(self, log):
        def fake(tool, args, **kw):
            log.append((tool, args.get("state_group")))
            if tool == af.TOOLS["positions"]:
                return {"data": {"positions": [{"symbol": "ABC", "quantity": "4.0",
                                                "average_buy_price": "10.0"}]}}
            if tool == af.TOOLS["orders"]:
                if args.get("state_group") == "open":
                    return {"data": {"orders": [{"id": "o1", "symbol": "ABC",
                                                 "side": "sell", "state": "confirmed"}]}}
                return {"data": {"orders": [
                    {"id": "f1", "symbol": "ABC", "side": "sell", "state": "filled"},
                    {"id": "c1", "symbol": "ABC", "side": "buy", "state": "cancelled"}]}}
            return {"data": {"total_value": "3281.50", "cash": "426.50"}}
        return fake

    def test_open_and_closed_groups_are_fetched_no_state_argument(self):
        """2026-12-15: the connector stopped accepting "state" and the run failed."""
        seen = []
        fake = self._caller([])

        def spy(tool, args, **kw):
            if tool == af.TOOLS["orders"]:
                seen.append(args)
            return fake(tool, args, **kw)
        got = af.fetch_all("123456789", caller=spy)
        self.assertEqual([a["state_group"] for a in seen], ["open", "closed"])
        self.assertFalse(any("state" in a for a in seen))
        self.assertEqual(len(got["orders"]["data"]["orders"]), 1)
        self.assertEqual([o["id"] for o in got["fills"]["data"]["orders"]], ["f1"])

    def test_every_page_of_open_orders_is_read(self):
        fake = self._caller([])

        def paged(tool, args, **kw):
            if tool == af.TOOLS["orders"] and args.get("state_group") == "open":
                if args.get("cursor") == "p2":
                    return {"data": {"orders": [{"id": "old", "symbol": "KSPI",
                                                 "side": "sell", "state": "confirmed"}]}}
                return {"data": {"orders": [{"id": "new", "symbol": "ABC", "side": "buy",
                                             "state": "confirmed"}], "next": "p2"}}
            return fake(tool, args, **kw)
        got = af.fetch_all("123456789", caller=paged)
        self.assertEqual(sorted(o["id"] for o in got["orders"]["data"]["orders"]),
                         ["new", "old"])

    def test_a_cursor_that_never_ends_fails_the_fetch(self):
        fake = self._caller([])

        def endless(tool, args, **kw):
            if tool == af.TOOLS["orders"]:
                return {"data": {"orders": [], "next": "again"}}
            return fake(tool, args, **kw)
        with self.assertRaises(af.FetchError):
            af.fetch_all("123456789", caller=endless, sleep=lambda s: None)

    def test_fills_are_read_by_when_they_changed_not_when_placed(self):
        """DDI's deal exit was placed weeks before it filled (2026-12-14)."""
        seen = []
        fake = self._caller([])

        def spy(tool, args, **kw):
            if args.get("state_group") == "closed":
                seen.append(args)
            return fake(tool, args, **kw)
        af.fetch_all("123456789", caller=spy, today="2026-12-14")
        self.assertEqual(seen[0].get("updated_at_gte"), "2026-11-14")
        self.assertNotIn("created_at_gte", seen[0])

    def test_only_read_only_tools_are_ever_called(self):
        log = []
        af.fetch_all("123456789", caller=self._caller(log))
        called = {t for t, _ in log}
        self.assertEqual(called, set(af.TOOLS.values()))
        self.assertFalse(any("place" in t or "cancel" in t for t in called))

    def test_benchmarks_are_fetched_with_the_rest(self):
        log = []
        got = af.fetch_all("123456789", caller=self._caller(log))
        self.assertIn(af.TOOLS["quotes"], [t for t, _ in log])
        self.assertIn("benchmarks", got)

    def test_a_failed_benchmark_quote_does_not_fail_the_fetch(self):
        log = []
        inner = self._caller(log)

        def flaky(tool, args, **kw):
            if tool == af.TOOLS["quotes"]:
                raise af.FetchError("connector timed out")
            return inner(tool, args, **kw)
        got = af.fetch_all("123456789", caller=flaky)
        self.assertNotIn("benchmarks", got)
        self.assertIn("portfolio", got)

    def test_a_bad_payload_aborts_the_whole_fetch(self):
        def bad(tool, args, **kw):
            if tool == af.TOOLS["positions"]:
                return {"data": {"positions": []}}
            return {"data": {"orders": []}}
        with self.assertRaises(af.FetchError):
            af.fetch_all("123456789", caller=bad, sleep=lambda s: None)

    def test_an_echoed_reply_gets_a_fresh_try(self):
        # 2026-10-13: the positions reply came back as the request, echoed.
        log, inner = [], self._caller([])
        echoes = {"positions": 1, "open": 1}

        def flaky(tool, args, **kw):
            key = "positions" if tool == af.TOOLS["positions"] else args.get("state_group")
            log.append(key)
            if echoes.get(key):
                echoes[key] -= 1
                return {"data": {"account_number": "123456789"}}
            return inner(tool, args, **kw)
        got = af.fetch_all("123456789", caller=flaky, sleep=lambda s: None)
        self.assertEqual(log.count("positions"), 2)
        self.assertEqual(len(got["orders"]["data"]["orders"]), 1)   # the open order kept


class TestRetries(unittest.TestCase):
    """A session that starts before the connector answers in prose; that is retried."""

    def _patch(self, replies):
        real = af._call_once
        it = iter(replies)

        def fake(tool, args, **kw):
            r = next(it)
            if isinstance(r, Exception):
                raise r
            return r
        af._call_once = fake
        self.addCleanup(lambda: setattr(af, "_call_once", real))

    def test_recovers_when_the_connector_turns_up(self):
        self._patch([af.FetchError("no JSON object in reply: tool not available"),
                     {"data": {"positions": []}}])
        self.assertEqual(af.call("t", {}, sleep=lambda s: None), {"data": {"positions": []}})

    def test_gives_up_after_the_last_attempt_and_says_so(self):
        self._patch([af.FetchError("no JSON")] * 4)
        with self.assertRaises(af.FetchError) as c:
            af.call("t", {}, attempts=4, sleep=lambda s: None)
        self.assertIn("after 4 attempts", str(c.exception))


class TestAllowlist(unittest.TestCase):
    def test_every_tool_is_a_robinhood_getter(self):
        for name in af.TOOLS.values():
            self.assertTrue(name.startswith(af.MCP_PREFIX), name)
            self.assertIn("__get_", name)

    def test_nothing_that_writes_is_in_the_map(self):
        for name in af.TOOLS.values():
            for verb in ("place", "cancel", "review", "pay", "transfer", "swap"):
                self.assertNotIn(verb, name.lower(), name)

    def test_a_renamed_connector_is_a_flag_not_a_patch(self):
        t = af.tools("mcp__other_robinhood__")
        self.assertEqual(t["positions"], "mcp__other_robinhood__get_equity_positions")

    def test_the_paybox_connector_is_never_named(self):
        """PayBox exposes get_portfolio too, and it moves money."""
        for name in af.TOOLS.values():
            self.assertNotIn("PayBox", name)


class TestErrorOnlyReply(unittest.TestCase):
    def test_an_error_only_reply_is_no_data(self):
        from unittest import mock
        reply = ('{"data": {"error": "The tool mcp__claude_ai_robinhood__get_equity_orders '
                 'isn\'t available in this session."}}')
        done = mock.Mock(returncode=0, stdout=reply, stderr="")
        with mock.patch.object(af.subprocess, "run", return_value=done):
            with self.assertRaises(af.FetchError):
                af._call_once("t", {})
        ok = mock.Mock(returncode=0, stdout='{"data": {"orders": []}}', stderr="")
        with mock.patch.object(af.subprocess, "run", return_value=ok):
            self.assertEqual(af._call_once("t", {}), {"data": {"orders": []}})


class TestBrokerEnv(unittest.TestCase):
    def test_long_lived_token_never_reaches_broker_sessions(self):
        import agent_execute as ae
        from unittest import mock
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "t", "HOME": "/h"}):
            for env in (af._broker_env(), ae._broker_env()):
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
                self.assertEqual(env["HOME"], "/h")
                self.assertEqual(env["CLAUDE_CODE_MCP_CONNECTOR_PREWAIT_MS"], "30000")
                self.assertEqual(env["MCP_CONNECTION_NONBLOCKING"], "false")


if __name__ == "__main__":
    unittest.main()
