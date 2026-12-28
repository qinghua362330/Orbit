"""本地会话和按请求计量回归，真实原版 CLI 只使用模拟上游。"""

import json
import os
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import mock_model
from gateway import MAX_SESSIONS, Gateway, start_gateway
from runtime import Failure, Slot
from schema import Request, digest

A = "session-local-client-A"
B = "session-local-client-B"
OPTIONS = {"model": "sonnet", "max_tokens": 512}
TOOL = {
    "name": "lookup",
    "description": "查询订单状态",
    "input_schema": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    },
}


class SessionClaimTests(unittest.TestCase):
    """Exercise the real session registry without listening or launching a CLI."""

    def setUp(self):
        self.enterContext(
            patch.object(ThreadingHTTPServer, "__init__", return_value=None)
        )
        self.enterContext(patch.object(ThreadingHTTPServer, "server_close"))
        self.enterContext(patch.object(Slot, "launch"))
        self.g = Gateway([A, B], "http://127.0.0.1:1", 0, 60)
        self.addCleanup(self.g.server_close)
        self.owner = digest(A)

    def request(self, text, history=(), model="sonnet"):
        req = Request(
            {
                **OPTIONS,
                "model": model,
                "messages": [*history, {"role": "user", "content": text}],
            }
        )
        req.path = "/v1/messages"
        req.previous_id = req.response_id = None
        req.chat = False
        return req

    def finish(self, text, *, owner=None, identity=None):
        req = self.request(text)
        slot = self.g.claim(owner or self.owner, req, identity)
        self.g.keep(slot, req, {"content": [{"type": "text", "text": "ok"}]})
        return slot

    def test_blank_session_cannot_drop_history(self):
        sid = self.g.prepare_session(self.owner, {})["id"]
        history = [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "ok"},
        ]
        follow = self.request("next", history)
        for identity in (sid, None):
            with self.assertRaises(Failure) as error:
                self.g.claim(self.owner, follow, identity)
            self.assertEqual(error.exception.code, 409)
        first = self.finish("first")
        with self.assertRaises(Failure) as error:
            self.g.claim(self.owner, follow, sid)
        self.assertEqual(error.exception.code, 409)
        self.assertIs(self.g.claim(self.owner, follow), first)
        blank = self.g.claim(self.owner, self.request("fresh", model="haiku"), sid)
        self.assertEqual((blank.id, blank.model), (sid, "haiku"))

    def test_independent_requests_recycle_least_recently_used_session(self):
        retained = self.finish("first")
        oldest = self.finish("second")
        for i in range(MAX_SESSIONS - 2):
            self.finish(str(i))
        self.finish("refresh first", identity=retained.id)
        latest = self.finish("new")
        self.assertEqual(len(self.g.saved), MAX_SESSIONS)
        self.assertIn(retained.id, self.g.saved)
        self.assertIn(latest.id, self.g.saved)
        self.assertNotIn(oldest.id, self.g.saved)
        history = [
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "ok"},
        ]
        with self.assertRaises(Failure) as error:
            self.g.claim(self.owner, self.request("continue", history))
        self.assertEqual(error.exception.code, 409)
        self.g.reaper.shutdown(wait=True)
        self.assertTrue(oldest.closed)
        self.assertFalse(oldest.root.exists())

    def test_standby_never_evicts_user_history_and_is_released_first(self):
        reserved = self.finish("earlier")
        standby = self.g.prepare_session(self.owner, {"auto_claim": True}, standby=True)
        with patch("gateway.MAX_SESSIONS", 2):
            with self.assertRaises(Failure) as error:
                self.g.prepare_session(self.owner, {}, standby=True)
            self.assertEqual(error.exception.code, 429)
            added = self.finish("different budget")
            self.assertIn(reserved.id, self.g.saved)
            self.assertNotIn(standby["id"], self.g.saved)
            self.assertIn(added.id, self.g.saved)

    def test_explicit_auto_claim_has_priority_over_newer_standby(self):
        client = self.g.prepare_session(
            self.owner, {**OPTIONS, "name": "client", "auto_claim": True}
        )
        standby = self.g.prepare_session(
            self.owner, {**OPTIONS, "auto_claim": True}, standby=True
        )
        self.assertEqual(self.finish("first").id, client["id"])
        self.assertEqual(self.finish("second").id, standby["id"])
        self.assertFalse(self.g.saved[standby["id"]].reserved)
        self.assertTrue(self.g.saved[client["id"]].reserved)

    def test_capacity_preserves_explicit_pending_and_foreign_sessions(self):
        sid = self.g.prepare_session(self.owner, {})["id"]
        self.finish("reserved", identity=sid)
        named = self.g.prepare_session(
            self.owner, {**OPTIONS, "name": "named", "auto_claim": True}
        )
        self.assertEqual(self.finish("auto-claimed").id, named["id"])
        waiting = self.finish("unanswered")
        waiting.pending = {"tool-use": None}
        self.finish("someone else", owner=digest(B))
        before = list(self.g.saved)
        with patch("gateway.MAX_SESSIONS", len(before)):
            with self.assertRaises(Failure) as error:
                self.g.claim(self.owner, self.request("no room"))
            self.assertEqual(error.exception.code, 429)
        self.assertEqual(list(self.g.saved), before)
        with patch("gateway.MAX_SESSIONS", len(before) + 1):
            self.finish("evictable")
            latest = self.finish("replacement")
        self.assertEqual(list(self.g.saved), [*before, latest.id])


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.calls = self.enterContext(
            patch.object(mock_model, "_reply", wraps=mock_model._reply)
        )
        mock = mock_model.start_mock()
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        gateway = start_gateway(
            [A, B], port=0, base_url=f"http://127.0.0.1:{mock.server_port}"
        )
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        self.port = gateway.server_port

    def api(self, path, body=None, *, session=None, key=A, status=200, method=None):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-api-key"] = key
        if session:
            headers["X-Session-ID"] = session
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=40)) as conn:
            conn.request(
                method or ("GET" if body is None else "POST"),
                path,
                None if body is None else json.dumps(body).encode(),
                headers,
            )
            with conn.getresponse() as response:
                data = json.load(response)
                self.assertEqual(response.status, status, data)
                if path == "/v1/messages" and status == 200:
                    self.session_id = response.getheader("X-Session-ID")
                    self.request_id = response.getheader("X-Request-ID")
                    self.assertRegex(self.request_id, r"^req_[0-9a-f]{32}$")
                    if session:
                        self.assertEqual(self.session_id, session)
                return data

    def warm(self, **params):
        prepared = self.api(
            "/v1/sessions", {**OPTIONS, "name": "订单测试", **params}, status=201
        )
        self.assertTrue(prepared["warm"])
        self.assertEqual(prepared["state"], "idle")
        self.assertEqual(prepared["turns"], 0)
        self.assertEqual(prepared["name"], "订单测试")
        self.assertGreater(prepared["pid"], 0)
        os.kill(prepared["pid"], 0)  # 信号 0 只检查进程存在性。
        return prepared

    def ask(self, text, session=None, *, key=A, status=200, **options):
        body = {**OPTIONS, **options, "messages": [{"role": "user", "content": text}]}
        return self.api("/v1/messages", body, session=session, key=key, status=status)

    def usage(self, session=None, key=A):
        suffix = "?session=" + session if session else ""
        report = self.api("/v1/usage" + suffix, key=key)
        self.assertEqual(report["record_errors"], 0)
        return report

    def test_preheat_and_targeted_conversation(self):
        warm = self.warm()
        sid = warm["id"]
        self.assertEqual(self.api("/v1/sessions", key=B)["data"], [])
        self.assertEqual(self.usage()["totals"]["requests"], 0)
        self.ask("foreign", sid, key=B, status=409)
        self.api("/v1/sessions/" + sid, key=B, method="DELETE", status=404)
        self.calls.assert_not_called()
        first = self.ask("private-message-618", sid)
        self.assertIn("private-message-618", first["content"][0]["text"])
        self.ask("wrong model", sid, model="haiku", status=409)
        self.ask("wrong prompt", sid, system="different", status=409)
        self.ask("foreign", sid, key=B, status=409)
        self.assertEqual(self.calls.call_count, 1)
        second = self.ask("history?", sid)
        self.assertIn("private-message-618", second["content"][0]["text"])
        self.assertEqual(self.calls.call_count, 2)
        (active,) = self.api("/v1/sessions")["data"]
        self.assertEqual(
            (active["id"], active["pid"], active["turns"]), (sid, warm["pid"], 2)
        )
        report = self.usage(sid)
        self.assertEqual(report["totals"]["requests"], 2)
        self.assertEqual(report["totals"]["reused"], 2)
        self.assertNotIn("private-message-618", str(report))
        self.api("/v1/sessions/" + sid, method="DELETE")
        self.ask("closed", sid, status=409)
        self.assertEqual(self.usage(sid)["totals"]["requests"], 2)
        self.assertEqual(self.calls.call_count, 2)

    def test_blank_session_accepts_new_profile_once(self):
        warm = self.warm()
        self.calls.assert_not_called()
        sid = warm["id"]
        self.ask("first message", sid, model="haiku")
        (updated,) = self.api("/v1/sessions")["data"]
        self.assertEqual(updated["id"], sid)
        self.assertEqual(updated["model"], "haiku")
        self.assertNotEqual(updated["pid"], warm["pid"])
        self.assertFalse(self.usage(sid)["recent"][0]["reused"])
        self.ask("restore old profile", sid, status=409)
        self.assertEqual(self.calls.call_count, 1)

    def test_only_opted_in_session_is_claimed_automatically(self):
        owned = self.warm()
        auto = self.warm(auto_claim=True)
        self.calls.assert_not_called()
        self.ask("auto")
        self.assertEqual(self.session_id, auto["id"])
        self.ask("new")
        self.assertNotIn(self.session_id, [auto["id"], owned["id"]])
        self.assertEqual(self.usage(owned["id"])["totals"]["requests"], 0)
        self.assertEqual(self.usage(auto["id"])["totals"]["requests"], 1)

    def test_tool_and_result_metered_separately(self):
        warm = self.warm(tools=[TOOL])
        sid = warm["id"]
        self.calls.assert_not_called()
        first = self.ask("lookup", sid, tools=[TOOL])
        first_id = self.request_id
        self.assertEqual(first["stop_reason"], "tool_use")
        (call,) = first["content"]
        self.assertEqual(call["input"], {"id": "42"})
        (waiting,) = self.api("/v1/sessions")["data"]
        self.assertEqual(waiting["state"], "waiting_tool")
        self.assertEqual(waiting["pid"], warm["pid"])
        (row,) = self.usage(sid)["recent"]
        self.assertEqual((row["status"], row["request_id"]), ("tool", first_id))
        self.assertIsNone(row["first_ms"])
        self.assertEqual(
            (row["history_mode"], row["first_block_kind"]), ("warm", "tool")
        )
        self.assertLessEqual(row["message_start_ms"], row["first_block_ms"])
        result = [
            {"type": "tool_result", "tool_use_id": call["id"], "content": "private-42"}
        ]
        self.ask(result, sid, tools=[TOOL], key=B, status=409)
        self.ask(result, sid, tools=[TOOL], max_tokens=1024, status=409)
        final = self.ask(result, sid, tools=[TOOL])
        last_id = self.request_id
        self.assertEqual(final["content"][0]["text"], "result: private-42")
        self.ask(result, sid, tools=[TOOL], status=409)
        self.assertEqual(self.calls.call_count, 2)
        report = self.usage(sid)
        self.assertEqual(report["totals"]["requests"], 2)
        self.assertEqual(report["totals"]["input_tokens"], 20)
        self.assertEqual(report["totals"]["output_tokens"], 6)
        self.assertEqual(report["totals"]["total_tokens"], 26)
        self.assertNotEqual(first_id, last_id)
        self.assertEqual(
            [(r["request_id"], r["status"]) for r in report["recent"]],
            [(last_id, "ok"), (first_id, "tool")],
        )
        self.assertIsNotNone(report["recent"][0]["first_ms"])
        last = report["recent"][0]
        self.assertEqual(
            (last["history_mode"], last["first_block_kind"]), ("tool", "text")
        )
        self.assertIsNone(last["cli_init_ms"])
        self.assertGreaterEqual(last["intake_ms"], 0)
        self.assertLessEqual(last["dispatch_ms"], last["message_start_ms"])
        self.assertLessEqual(last["message_start_ms"], last["first_block_ms"])
        self.assertLessEqual(last["first_block_ms"], last["first_ms"])
        self.assertLessEqual(last["first_ms"], last["elapsed_ms"])
        self.assertNotIn("private-42", str(report))
        self.assertEqual(self.usage(sid, B)["recent"], [])

    def test_missing_counters_and_cumulative_snapshots(self):
        # Override only the local fixture's serialized SSE, never the gateway parser.
        snapshots = [
            (
                {
                    "input_tokens": 17,
                    "output_tokens": 1,
                    "cache_read_input_tokens": 60,
                    "cache_creation_input_tokens": 20,
                },
                {"input_tokens": 20, "output_tokens": 5, "cache_read_input_tokens": 60},
            ),
            (
                {"input_tokens": 20, "cache_creation_input_tokens": 0},
                {"input_tokens": 20, "output_tokens": 2, "cache_read_input_tokens": 0},
            ),
            ({"input_tokens": 90}, {"output_tokens": 4}),
            ({}, {}),
        ]

        def encode(event, **kwargs):
            current = snapshots[self.calls.call_count - 1]
            if event["type"] == "message_start":
                event["message"]["usage"] = current[0]
            if event["type"] == "message_delta":
                event["usage"] = current[1]
            return json.dumps(event, **kwargs)

        patched = SimpleNamespace(loads=json.loads, dumps=encode)
        with patch.object(mock_model, "json", patched):
            sid = self.warm()["id"]
            for i in range(len(snapshots)):
                self.ask(f"message-{i}", sid)
        report = self.usage(sid)
        a, b, c, d = reversed(report["recent"])
        self.assertEqual(
            (a["input_tokens"], a["output_tokens"], a["total_tokens"]), (20, 5, 105)
        )
        self.assertEqual(a["cache_hit_rate"], 0.6)
        self.assertEqual(b["cache_hit_rate"], 0)
        self.assertFalse(b["unknown_usage"])
        self.assertIsNone(c["cache_read_input_tokens"])
        self.assertIsNone(c["cache_hit_rate"])
        self.assertTrue(c["unknown_usage"])
        for field in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            self.assertIsNone(d[field])
        total = report["totals"]
        self.assertEqual(total["requests"], 4)
        self.assertEqual(total["unknown_usage"], 2)
        self.assertEqual(total["total_tokens"], 221)
        self.assertEqual(total["cache_hit_rate"], 60 / 120)

    def test_usage_filters_and_isolation(self):
        self.api("/v1/usage", key=None, status=401)
        self.api("/v1/usage?limit=-1", status=400)
        self.api("/v1/usage?since_ms=invalid", status=400)
        self.ask("alpha")
        sid = self.session_id
        self.ask("beta")
        other = self.session_id
        self.ask("gamma", key=B)
        foreign = self.session_id
        self.assertNotEqual(sid, other)
        self.assertEqual(self.usage()["totals"]["requests"], 2)
        self.assertEqual(self.usage(key=B)["totals"]["requests"], 1)
        for selected in (sid, other):
            report = self.usage(selected)
            self.assertEqual(report["totals"]["requests"], 1)
            self.assertEqual(report["recent"][0]["session"], selected)
            self.assertEqual(self.usage(selected, B)["totals"]["requests"], 0)
        self.assertEqual(self.usage(foreign)["recent"], [])
        limited = self.api("/v1/usage?limit=1&since_ms=9007199254740992")
        self.assertEqual(len(limited["recent"]), 1)
        self.assertEqual(limited["totals"]["requests"], 2)
        self.assertEqual(limited["today"]["requests"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
